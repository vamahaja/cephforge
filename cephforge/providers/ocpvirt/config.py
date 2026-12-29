"""Credential, namespace-config and custom-config handling of the ocpvirt provider.

Three inputs describe an OCP Virtualization run:

* the configuration or credentials (``--config`` / ``--credentials``):
  ``provider.ocpvirt`` with the API ``token`` and optional CA / SSH key settings
  (auth only);
* the namespace config ``conf/providers/ocpvirt/<ocpvirt_namespace>.yaml`` with the API
  server, namespace, storage class, network and datasource short names;
* ``--custom-config`` keys (profile, cpu, memory, batch sizes, secure boot).

:class:`OcpVirtConfig` merges the first two (the credentials/config wins on
conflicting keys) and validates the result.
:class:`OcpVirtCustomConfig` normalises the custom-config keys.

Secrets (token, CA data) are kept out of ``repr`` and error messages.
"""

import base64
import binascii
import ipaddress
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional
from urllib.parse import urlsplit

from cephforge.core.config import load_yaml_mapping, provider_conf_dir
from cephforge.core.exceptions import ValidationError
from cephforge.core.logger import get_logger

logger = get_logger("providers.ocpvirt.config")

# conf/providers/ocpvirt (packaged with the wheel).
DEFAULT_CONF_DIR = provider_conf_dir("ocpvirt")

DEFAULT_PROFILE = "o1.large"
DEFAULT_ROOT_DISK_SIZE = "80Gi"
DEFAULT_SECURE_BOOT = True
DEFAULT_PVC_BATCH_SIZE = 3
DEFAULT_VM_BATCH_SIZE = 1
DEFAULT_ACCESS_MODES = ("ReadWriteOnce",)

_NAMESPACE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
_DNS_LABEL_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
_DNS_SUBDOMAIN_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")
_NETWORK_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._/-]{0,251}[A-Za-z0-9])?$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{1,8192}$")
_MEMORY_RE = re.compile(r"^[1-9][0-9]*(Ti|Gi|Mi|T|G|M)$")
_QUANTITY_RE = re.compile(r"^[1-9][0-9]*(Ti|Gi|Mi|Ki|T|G|M|K)$")
_IMAGE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,254}$")
_PEM_MARKER = b"-----BEGIN CERTIFICATE-----"
_VALID_ACCESS_MODES = (
    "ReadWriteOnce",
    "ReadWriteMany",
    "ReadOnlyMany",
    "ReadWriteOncePod",
)
_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")
DATASOURCE_PREFIX = "datasource://"


def _first_value(overrides: Mapping[str, Any], *keys: str) -> Optional[Any]:
    """Return the first non-empty value among ``keys`` (aliases)."""
    for key in keys:
        value = overrides.get(key)
        if value is not None and value != "":
            return value
    return None


def _int_option(overrides: Mapping[str, Any], key: str, default: int) -> int:
    """Return a positive int option; invalid values fall back to the default."""
    raw = overrides.get(key)
    if raw is None or raw == "":
        return default
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        logger.warning("Ignoring invalid %s; using the default %d", key, default)
        return default


def normalize_cpu(value: Any) -> int:
    """Return ``ocpvirt_cpu`` as a positive integer."""
    try:
        cores = int(str(value).strip())
    except (TypeError, ValueError):
        cores = 0
    if cores < 1:
        raise ValidationError(
            "Invalid ocpvirt_cpu; expected a positive integer (vCPU cores)."
        )
    return cores


def normalize_memory(value: Any) -> str:
    """Return ``ocpvirt_memory`` as a quantity (``16Gi``) or integer GiB value."""
    text = str(value).strip() if value is not None else ""
    if _MEMORY_RE.match(text):
        return text
    if text.isdigit() and int(text) > 0:
        return f"{int(text)}Gi"
    raise ValidationError(
        "Invalid ocpvirt_memory; expected a Kubernetes quantity "
        "(e.g. 16Gi) or an integer GiB value."
    )


def normalize_secure_boot(value: Any) -> bool:
    """Return ``ocpvirt_secure_boot`` as a bool (default True)."""
    if value is None or value == "":
        return DEFAULT_SECURE_BOOT
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise ValidationError(
        "Invalid ocpvirt_secure_boot; expected true or false "
        "(e.g. --custom-config ocpvirt_secure_boot=false)."
    )


@dataclass(frozen=True)
class OcpVirtCustomConfig:
    """Normalised ocpvirt ``--custom-config`` values.

    Supported keys (hyphen aliases such as ``ocpvirt-cpu`` are accepted):
    ``ocpvirt_namespace``, ``ocpvirt_profile`` (instance type, default
    ``o1.large``), ``ocpvirt_cpu`` + ``ocpvirt_memory`` (custom sizing, both
    required, mutually exclusive with the profile), ``ocpvirt_secure_boot``
    (default true), ``pvc_batch_size`` (default 3) and ``vm_batch_size``
    (default 1).
    """

    namespace_name: Optional[str] = None
    pvc_batch_size: int = DEFAULT_PVC_BATCH_SIZE
    vm_batch_size: int = DEFAULT_VM_BATCH_SIZE
    profile: Optional[str] = DEFAULT_PROFILE
    cpu: Optional[int] = None
    memory: Optional[str] = None
    secure_boot: bool = DEFAULT_SECURE_BOOT

    @property
    def custom_sizing(self) -> bool:
        """True when explicit cpu + memory are used instead of a profile."""
        return self.cpu is not None and self.memory is not None

    @classmethod
    def from_mapping(
        cls, custom_config: Optional[Mapping[str, Any]]
    ) -> "OcpVirtCustomConfig":
        """Parse and validate the custom-config mapping.

        Raises:
            ValidationError: On an invalid value, when only one of cpu/memory
                is set, or when a profile is combined with cpu/memory.
        """
        overrides = custom_config or {}
        namespace_name = _first_value(overrides, "ocpvirt_namespace")
        if namespace_name is not None and not _NAMESPACE_NAME_RE.match(
            str(namespace_name)
        ):
            raise ValidationError(
                "ocpvirt_namespace may only contain letters, digits, '_' and "
                "'-' (at most 63 characters)."
            )

        profile = _first_value(overrides, "ocpvirt_profile", "ocpvirt-profile")
        if profile is not None and not _DNS_SUBDOMAIN_RE.match(str(profile)):
            raise ValidationError("Invalid ocpvirt_profile name.")
        cpu_raw = _first_value(overrides, "ocpvirt_cpu", "ocpvirt-cpu")
        memory_raw = _first_value(overrides, "ocpvirt_memory", "ocpvirt-memory")
        secure_boot = normalize_secure_boot(
            _first_value(overrides, "ocpvirt_secure_boot", "ocpvirt-secure-boot")
        )

        if (cpu_raw is None) != (memory_raw is None):
            raise ValidationError(
                "ocpvirt_cpu and ocpvirt_memory must both be set for custom "
                "sizing (e.g. -c ocpvirt_cpu=4 -c ocpvirt_memory=16Gi)."
            )
        if cpu_raw is not None and profile is not None:
            raise ValidationError(
                "ocpvirt_profile is mutually exclusive with ocpvirt_cpu/"
                "ocpvirt_memory; omit the profile when using custom resources."
            )

        common: Dict[str, Any] = dict(
            namespace_name=str(namespace_name) if namespace_name else None,
            pvc_batch_size=_int_option(
                overrides, "pvc_batch_size", DEFAULT_PVC_BATCH_SIZE
            ),
            vm_batch_size=_int_option(
                overrides, "vm_batch_size", DEFAULT_VM_BATCH_SIZE
            ),
            secure_boot=secure_boot,
        )
        if cpu_raw is not None:
            return cls(
                profile=None,
                cpu=normalize_cpu(cpu_raw),
                memory=normalize_memory(memory_raw),
                **common,
            )
        return cls(profile=str(profile or DEFAULT_PROFILE), **common)


def validate_datasource_url(url: Any, label: str) -> str:
    """Return ``url`` when it is a full ``datasource://<namespace>/<name>`` URL.

    Raises:
        ValidationError: If the URL has another scheme, lacks the namespace or
            name part, or either part is not a valid Kubernetes name.
    """
    text = str(url).strip()
    if not text.startswith(DATASOURCE_PREFIX):
        raise ValidationError(f"{label} must start with datasource://")
    parts = text[len(DATASOURCE_PREFIX) :].strip("/").split("/")
    if len(parts) != 2 or not all(parts):
        raise ValidationError(
            f"{label} must be a full datasource://<namespace>/<name> URL"
        )
    if not _DNS_LABEL_RE.match(parts[0]) or not _DNS_SUBDOMAIN_RE.match(parts[1]):
        raise ValidationError(f"{label} has an invalid namespace or name")
    return f"{DATASOURCE_PREFIX}{parts[0]}/{parts[1]}"


def resolve_image_name(
    image_name: Any, datasources: Optional[Mapping[str, Any]]
) -> str:
    """Expand a short ``datasource://<short>`` name using the namespace config.

    Names that are not ``datasource://`` URLs are returned stripped and
    unchanged (they are validated when the image source is built). A full
    ``datasource://<namespace>/<name>`` URL is validated and returned.

    Raises:
        ValidationError: If a short name has no entry in ``datasources`` or a
            datasource URL is malformed.
    """
    image = str(image_name).strip()
    if not image.startswith(DATASOURCE_PREFIX):
        return image

    rest = image[len(DATASOURCE_PREFIX) :].strip("/")
    if "/" in rest:
        return validate_datasource_url(image, "image-name")

    if datasources is not None and not isinstance(datasources, Mapping):
        raise ValidationError(
            "datasources must be a mapping in conf/providers/ocpvirt."
        )
    full_url = (datasources or {}).get(rest)
    if not full_url:
        raise ValidationError(
            "image-name needs a full datasource://<namespace>/<name> URL or a "
            "matching entry under datasources in conf/providers/ocpvirt/<name>.yaml."
        )
    return validate_datasource_url(full_url, f"datasources.{rest}")


def validate_image_reference(image: str) -> str:
    """Return a registry image reference when it only has safe characters."""
    if not _IMAGE_REF_RE.match(image):
        raise ValidationError("image-name is not a valid image reference.")
    return image


def _text(value: Any, label: str, pattern: "re.Pattern[str]") -> str:
    """Return ``value`` as str when it matches ``pattern``."""
    text = str(value).strip() if value is not None else ""
    if not pattern.match(text):
        raise ValidationError(f"Invalid {label} in the ocpvirt configuration.")
    return text


def _expand_path(value: Any) -> str:
    """Return a stripped path with ``~`` expanded ('' when unset)."""
    if not value:
        return ""
    return os.path.expanduser(str(value).strip())


def _access_modes(value: Any) -> List[str]:
    """Return validated PVC access modes (default ReadWriteOnce)."""
    if value is None or value == "" or value == []:
        return list(DEFAULT_ACCESS_MODES)
    modes = [value] if isinstance(value, str) else value
    if not isinstance(modes, (list, tuple)) or not all(
        isinstance(mode, str) and mode in _VALID_ACCESS_MODES for mode in modes
    ):
        raise ValidationError(
            "access_modes must be a list of valid PVC access modes "
            f"({', '.join(_VALID_ACCESS_MODES)})."
        )
    return list(modes)


def _decode_ca_data(value: Any) -> str:
    """Decode ``certificate_authority_data`` (base64 PEM); returns PEM text."""
    try:
        pem = base64.b64decode(str(value).strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValidationError(
            "certificate_authority_data is not valid base64."
        ) from exc
    if _PEM_MARKER not in pem:
        raise ValidationError("certificate_authority_data is not a PEM certificate.")
    try:
        return pem.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValidationError(
            "certificate_authority_data is not a PEM certificate."
        ) from exc


def _validate_subnet(value: Any) -> str:
    """Return the CIDR text of an explicit subnet hint ('' when unset)."""
    if not value:
        return ""
    try:
        return str(ipaddress.ip_network(str(value).strip(), strict=False))
    except ValueError as exc:
        raise ValidationError("Invalid subnet in the ocpvirt configuration.") from exc


def artifactory_token(config: Optional[Mapping[str, Any]]) -> str:
    """Return ``artifactory.token`` of the merged configuration ('' when unset).

    Raises:
        ValidationError: If the section is not a mapping or the token has an
            invalid format. The value is never echoed.
    """
    section = (config or {}).get("artifactory")
    if section is None:
        return ""
    if not isinstance(section, Mapping):
        raise ValidationError("The 'artifactory' section must be a mapping.")
    token = str(section.get("token") or "")
    if token and not _TOKEN_RE.fullmatch(token):
        raise ValidationError("token in artifactory has an invalid format.")
    return token


@dataclass(frozen=True)
class OcpVirtConfig:
    """Resolved credentials and namespace settings of one ocpvirt run.

    ``token`` and the CA data never appear in ``repr``.
    """

    server: str
    namespace: str
    storage_class: str
    token: str = field(repr=False)
    network: str = "default"
    subnet: str = ""
    root_disk_size: str = DEFAULT_ROOT_DISK_SIZE
    access_modes: List[str] = field(default_factory=lambda: list(DEFAULT_ACCESS_MODES))
    datasources: Dict[str, str] = field(default_factory=dict)
    ca_cert_data: str = field(default="", repr=False)
    ssl_ca_cert: str = ""
    private_key_path: str = ""

    def resolve_image(self, image_name: Any) -> str:
        """Resolve an image name (see :func:`resolve_image_name`)."""
        return resolve_image_name(image_name, self.datasources)

    @classmethod
    def from_mapping(cls, merged: Mapping[str, Any]) -> "OcpVirtConfig":
        """Validate a merged credential + namespace mapping.

        Raises:
            ValidationError: If a required key is missing or a value is
                unusable. Messages never contain the values.
        """
        if not merged.get("namespace"):
            raise ValidationError(
                "namespace is required in conf/providers/ocpvirt/<name>.yaml."
            )
        if not merged.get("server"):
            raise ValidationError(
                "server is required in conf/providers/ocpvirt/<name>.yaml."
            )
        if not merged.get("storage_class"):
            raise ValidationError(
                "storage_class is required in conf/providers/ocpvirt/<name>.yaml."
            )

        server = str(merged["server"]).strip().rstrip("/")
        parts = urlsplit(server)
        if parts.scheme != "https" or not parts.hostname or parts.username:
            raise ValidationError(
                "server in conf/providers/ocpvirt/<name>.yaml must be an https:// URL."
            )

        token = str(merged.get("token") or "")
        if not _TOKEN_RE.match(token):
            raise ValidationError(
                "token in provider.ocpvirt is missing or has an invalid format."
            )

        datasources = merged.get("datasources") or {}
        if not isinstance(datasources, dict):
            raise ValidationError(
                "datasources must be a mapping in conf/providers/ocpvirt."
            )
        for key, url in datasources.items():
            validate_datasource_url(url, f"datasources.{key}")

        root_disk_size = str(
            merged.get("root_disk_size") or DEFAULT_ROOT_DISK_SIZE
        ).strip()
        if not _QUANTITY_RE.match(root_disk_size):
            raise ValidationError("Invalid root_disk_size in conf/providers/ocpvirt.")

        ca_cert_data = ""
        if merged.get("certificate_authority_data"):
            ca_cert_data = _decode_ca_data(merged["certificate_authority_data"])
        ssl_ca_cert = _expand_path(merged.get("ssl_ca_cert"))
        if ssl_ca_cert and not os.path.isfile(ssl_ca_cert):
            raise ValidationError("ssl_ca_cert does not point to a readable file.")

        return cls(
            server=server,
            namespace=_text(merged["namespace"], "namespace", _DNS_LABEL_RE),
            storage_class=_text(
                merged["storage_class"], "storage_class", _DNS_SUBDOMAIN_RE
            ),
            token=token,
            network=_text(merged.get("network") or "default", "network", _NETWORK_RE),
            subnet=_validate_subnet(merged.get("subnet") or merged.get("network_cidr")),
            root_disk_size=root_disk_size,
            access_modes=_access_modes(merged.get("access_modes")),
            datasources={str(k): str(v).strip() for k, v in datasources.items()},
            ca_cert_data=ca_cert_data,
            ssl_ca_cert=ssl_ca_cert,
            private_key_path=_expand_path(merged.get("private_key_path")),
        )

    def with_storage_class(self, storage_class: Optional[str]) -> "OcpVirtConfig":
        """Return a copy using ``storage_class`` (unchanged when empty).

        Raises:
            ValidationError: If the name is not a valid Kubernetes name.
        """
        if not storage_class:
            return self
        return replace(
            self,
            storage_class=_text(storage_class, "storage_class", _DNS_SUBDOMAIN_RE),
        )

    @classmethod
    def from_sources(
        cls,
        cloud_cred: Optional[Mapping[str, Any]],
        namespace_name: Optional[str],
        conf_dir: Optional[Path] = None,
    ) -> "OcpVirtConfig":
        """Merge ``provider.ocpvirt`` with the namespace config file.

        The namespace config ``<conf_dir>/<namespace_name>.yaml`` provides the
        server, namespace, storage and network settings; keys of the
        provider section override same-named keys of the namespace config.

        Raises:
            ValidationError: If a section/file is missing or invalid.
        """
        auth = cls._auth_section(cloud_cred)
        namespace_config = cls._load_namespace_config(namespace_name, conf_dir)
        merged = dict(namespace_config)
        merged.update(auth)
        return cls.from_mapping(merged)

    @staticmethod
    def _auth_section(cloud_cred: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        """Return ``provider.ocpvirt`` after structural checks."""
        if not cloud_cred:
            raise ValidationError(
                "A configuration or credentials source is required for ocpvirt."
            )
        prov = cloud_cred.get("provider")
        if not prov or not isinstance(prov, dict):
            raise ValidationError("Missing 'provider' section in configuration.")
        section = prov.get("ocpvirt")
        if not section or not isinstance(section, dict):
            raise ValidationError(
                "Missing 'provider.ocpvirt' section in configuration."
            )
        if not section.get("token"):
            raise ValidationError("Missing 'token' in provider.ocpvirt.")
        return dict(section)

    @staticmethod
    def _load_namespace_config(
        namespace_name: Optional[str], conf_dir: Optional[Path]
    ) -> Dict[str, Any]:
        """Load ``conf/providers/ocpvirt/<name>.yaml`` (the name is validated first)."""
        if not namespace_name:
            raise ValidationError(
                "ocpvirt_namespace is required "
                "(--custom-config ocpvirt_namespace=<name>)."
            )
        if not _NAMESPACE_NAME_RE.match(str(namespace_name)):
            raise ValidationError(
                "ocpvirt_namespace may only contain letters, digits, '_' and "
                "'-' (at most 63 characters)."
            )
        directory = Path(conf_dir or DEFAULT_CONF_DIR).resolve()
        path = (directory / f"{namespace_name}.yaml").resolve()
        if path.parent != directory or not path.is_file():
            raise ValidationError(
                "OCP Virt namespace config "
                f"conf/providers/ocpvirt/{namespace_name}.yaml not found."
            )
        content = load_yaml_mapping(path, "the ocpvirt namespace config")
        if not content:
            raise ValidationError("The ocpvirt namespace config file is empty.")
        return content
