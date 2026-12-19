"""Credentials, ``--custom-config`` and VPC platform configuration for ibmc.

Three inputs are merged into one :class:`IbmcConfig`:

``globals.ibm-credentials`` of ``--credentials``
    ``access-key``, ``resource_group_id`` and ``dns_svc_id`` (required) plus
    ``service-url``, ``zone_name``, ``vpc_name``, ``zone_id_model_name`` (used
    when the platform file does not define them), ``private_key_path`` and the
    optional ``ssh_key_fingerprints`` / ``volume_profile``.
``conf/providers/ibmc/<ibmc_vpc>.yaml`` (optional)
    The platform of a VPC (see :class:`IbmcPlatform`): datacenters, subnets,
    security group, SSH key name, default profile. Selected with
    ``--custom-config ibmc_vpc=<name>``. Platform values win over the
    credential file.
``--custom-config``
    ``ibmc_vpc``, ``ibmc_profile``, ``ibmc_spawn_interval``, ``ibmc_max_workers``.

All problems raise :class:`~cephforge.core.exceptions.ValidationError`; messages
never contain credential values.
"""

import os
import random
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence
from urllib.parse import urlsplit

from cephforge.core.config import load_yaml_mapping, provider_conf_dir
from cephforge.core.exceptions import ValidationError
from cephforge.core.logger import get_logger

logger = get_logger("providers.ibmc.config")

DEFAULT_CONF_DIR = provider_conf_dir("ibmc")
DEFAULT_DNS_SERVICE_URL = "https://api.dns-svcs.cloud.ibm.com/v1"

CREDENTIALS_SECTION = "ibm-credentials"

DEFAULT_SPAWN_INTERVAL = 1.0
DEFAULT_MAX_WORKERS = 50
MAX_WORKERS_LIMIT = 256
MAX_SPAWN_INTERVAL = 3600.0

# Volume profile of the boot and data volumes: "general-purpose" on the
# ``ci-vpc-01`` VPC (no SDP there) and "sdp" everywhere else.
DEFAULT_VOLUME_PROFILE = "sdp"
GENERAL_PURPOSE_VOLUME_PROFILE = "general-purpose"
GENERAL_PURPOSE_VPC = "ci-vpc-01"

_API_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
_PLATFORM_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{5,127}$")
_DOMAIN_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_FINGERPRINT_RE = re.compile(r"^SHA256:[A-Za-z0-9+/=]{20,64}$")


def _text(value: Any, label: str, pattern: "re.Pattern[str]") -> str:
    """Return ``value`` as str when it matches ``pattern``."""
    text = str(value).strip() if value is not None else ""
    if not pattern.match(text):
        raise ValidationError(f"Invalid {label} in the ibmc configuration.")
    return text


def validate_name(value: Any, label: str) -> str:
    """Return ``value`` as a resource name (image, profile, subnet, ...)."""
    return _text(value, label, _NAME_RE)


def _optional_text(value: Any, label: str, pattern: "re.Pattern[str]") -> str:
    """Like :func:`_text` but an unset value yields ''."""
    if value is None or value == "":
        return ""
    return _text(value, label, pattern)


def _https_url(value: Any, label: str) -> str:
    """Return an https URL without credentials, query or fragment."""
    url = str(value).strip().rstrip("/") if value else ""
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username
        or parts.query
        or parts.fragment
    ):
        raise ValidationError(
            f"{label} in the ibmc configuration must be an https URL."
        )
    return url


def _expand_path(value: Any) -> str:
    """Return a stripped path with ``~`` expanded ('' when unset)."""
    if not value:
        return ""
    return os.path.expanduser(str(value).strip())


def _string_list(value: Any, label: str, pattern: "re.Pattern[str]") -> List[str]:
    """Return ``value`` as a list of strings matching ``pattern``."""
    if value is None or value == "" or value == []:
        return []
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, (list, tuple)):
        raise ValidationError(f"{label} in the ibmc configuration must be a list.")
    return [_text(item, label, pattern) for item in items]


def _string_map(value: Any, label: str) -> Dict[str, str]:
    """Return a mapping of validated names to validated names."""
    if value is None or value == {}:
        return {}
    if not isinstance(value, Mapping):
        raise ValidationError(f"{label} in the ibmc configuration must be a mapping.")
    return {
        _text(key, label, _NAME_RE): _text(item, label, _NAME_RE)
        for key, item in value.items()
    }


def _positive_float(raw: Any, key: str, maximum: float) -> float:
    try:
        number = float(str(raw).strip())
    except (TypeError, ValueError):
        number = -1.0
    if not 0 <= number <= maximum:
        raise ValidationError(
            f"Invalid {key}; expected a number between 0 and {maximum:g}."
        )
    return number


def _bounded_int(raw: Any, key: str, maximum: int) -> int:
    try:
        number = int(str(raw).strip())
    except (TypeError, ValueError):
        number = 0
    if not 1 <= number <= maximum:
        raise ValidationError(
            f"Invalid {key}; expected an integer from 1 to {maximum}."
        )
    return number


@dataclass(frozen=True)
class IbmcCustomConfig:
    """The ``ibmc_*`` keys of ``--custom-config``.

    Attributes:
        vpc: Name of the platform file ``conf/clouds/ibmc/<vpc>.yaml`` ('' = none).
        profile: Run-wide instance profile (wins over node ``flavor``).
        spawn_interval: Seconds between the starts of two instance creations.
        max_workers: Instances created concurrently.
    """

    vpc: str = ""
    profile: str = ""
    spawn_interval: float = DEFAULT_SPAWN_INTERVAL
    max_workers: int = DEFAULT_MAX_WORKERS

    @classmethod
    def from_mapping(cls, overrides: Optional[Mapping[str, Any]]) -> "IbmcCustomConfig":
        """Parse the custom-config mapping; other keys are ignored."""
        overrides = overrides or {}

        def option(key: str) -> Optional[Any]:
            value = overrides.get(key)
            return None if value is None or value == "" else value

        values: Dict[str, Any] = {}
        if option("ibmc_vpc") is not None:
            values["vpc"] = _text(option("ibmc_vpc"), "ibmc_vpc", _PLATFORM_NAME_RE)
        if option("ibmc_profile") is not None:
            values["profile"] = _text(option("ibmc_profile"), "ibmc_profile", _NAME_RE)
        if option("ibmc_spawn_interval") is not None:
            values["spawn_interval"] = _positive_float(
                option("ibmc_spawn_interval"), "ibmc_spawn_interval", MAX_SPAWN_INTERVAL
            )
        if option("ibmc_max_workers") is not None:
            values["max_workers"] = _bounded_int(
                option("ibmc_max_workers"), "ibmc_max_workers", MAX_WORKERS_LIMIT
            )
        return cls(**values)


@dataclass(frozen=True)
class IbmcPlatform:
    """The platform of one VPC (``conf/clouds/ibmc/<name>.yaml``).

    Attributes:
        vpc_name: Name of the VPC.
        service_url: Regional VPC API URL.
        dns_zone_name: DNS zone of the node records.
        datacenters: Zones of the VPC; one is picked per run.
        networks: Default subnet name per datacenter.
        subnet_catalog: ``{datacenter: {"ceph": [subnet names]}}`` for nodes
            placed with a ``location`` (spread round-robin).
        zone_aliases: Canonical zone labels (``zone-1``) to datacenters.
        private_key: Name of the SSH key registered in IBM Cloud.
        security_group: Security group of the primary interface.
        profile: Default instance profile.
        volume_profile: Boot/data volume profile ('' = default).
        ssh_key_fingerprints: Fingerprints of extra keys injected in the VMs.
    """

    vpc_name: str = ""
    service_url: str = ""
    dns_zone_name: str = ""
    datacenters: List[str] = field(default_factory=list)
    networks: Dict[str, str] = field(default_factory=dict)
    subnet_catalog: Dict[str, List[str]] = field(default_factory=dict)
    zone_aliases: Dict[str, str] = field(default_factory=dict)
    private_key: str = ""
    security_group: str = ""
    profile: str = ""
    volume_profile: str = ""
    ssh_key_fingerprints: List[str] = field(default_factory=list)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "IbmcPlatform":
        """Validate the content of a platform file."""
        catalog_raw = data.get("subnet_catalog") or {}
        if not isinstance(catalog_raw, Mapping):
            raise ValidationError(
                "subnet_catalog must be a mapping in conf/providers/ibmc."
            )
        catalog: Dict[str, List[str]] = {}
        for zone, racks in catalog_raw.items():
            if not isinstance(racks, Mapping):
                raise ValidationError("subnet_catalog entries must be mappings.")
            catalog[_text(zone, "subnet_catalog zone", _NAME_RE)] = _string_list(
                racks.get("ceph"), "subnet_catalog subnet", _NAME_RE
            )

        service_url = data.get("service_url")
        return cls(
            vpc_name=_optional_text(data.get("vpc_name"), "vpc_name", _NAME_RE),
            service_url=_https_url(service_url, "service_url") if service_url else "",
            dns_zone_name=_optional_text(
                data.get("dns_zone_name"), "dns_zone_name", _DOMAIN_RE
            ),
            datacenters=_string_list(data.get("datacenters"), "datacenters", _NAME_RE),
            networks=_string_map(data.get("networks"), "networks"),
            subnet_catalog=catalog,
            zone_aliases=_string_map(data.get("zone_aliases"), "zone_aliases"),
            private_key=_optional_text(
                data.get("private_key"), "private_key", _NAME_RE
            ),
            security_group=_optional_text(
                data.get("security_group"), "security_group", _NAME_RE
            ),
            profile=_optional_text(data.get("profile"), "profile", _NAME_RE),
            volume_profile=_optional_text(
                data.get("volume_profile"), "volume_profile", _NAME_RE
            ),
            ssh_key_fingerprints=_string_list(
                data.get("ssh_key_fingerprints"),
                "ssh_key_fingerprints",
                _FINGERPRINT_RE,
            ),
        )

    @classmethod
    def load(cls, vpc: str, conf_dir: Optional[Path] = None) -> "IbmcPlatform":
        """Load ``<conf_dir>/<vpc>.yaml`` (the name is validated first)."""
        if not _PLATFORM_NAME_RE.match(vpc):
            raise ValidationError(
                "ibmc_vpc may only contain letters, digits, '_' and '-'."
            )
        directory = Path(conf_dir or DEFAULT_CONF_DIR).resolve()
        path = (directory / f"{vpc}.yaml").resolve()
        if path.parent != directory or not path.is_file():
            raise ValidationError(
                f"IBM Cloud VPC config conf/providers/ibmc/{vpc}.yaml not found."
            )
        content = load_yaml_mapping(path, "the ibmc platform config")
        if not content:
            raise ValidationError("The ibmc platform config file is empty.")
        return cls.from_mapping(content)


@dataclass(frozen=True)
class IbmcConfig:
    """Resolved configuration of one ibmc run.

    ``access_key`` never appears in ``repr``.

    Attributes:
        zone: Datacenter of the run (default placement of nodes).
        available_datacenters: Every datacenter a node may be placed in.
        profile: Run-wide profile from ``ibmc_profile`` or the platform ('' if
            none); ``profile_from_cli`` tells whether the CLI set it.
    """

    access_key: str = field(repr=False)
    service_url: str
    dns_zone_name: str
    vpc_name: str
    zone: str
    resource_group_id: str
    dns_svc_id: str
    private_key_path: str = ""
    dns_service_url: str = DEFAULT_DNS_SERVICE_URL
    available_datacenters: List[str] = field(default_factory=list)
    platform: IbmcPlatform = field(default_factory=IbmcPlatform)
    profile: str = ""
    profile_from_cli: bool = False
    volume_profile: str = DEFAULT_VOLUME_PROFILE
    ssh_key_fingerprints: List[str] = field(default_factory=list)
    spawn_interval: float = DEFAULT_SPAWN_INTERVAL
    max_workers: int = DEFAULT_MAX_WORKERS

    def datacenter_subnets(self, datacenter: str) -> List[str]:
        """Return the candidate subnet names of a datacenter.

        The ``subnet_catalog`` racks are preferred, the ``networks`` entry of
        the datacenter is the fallback. Empty when the datacenter has none.
        """
        subnets = self.platform.subnet_catalog.get(datacenter) or []
        if subnets:
            return list(subnets)
        network = self.platform.networks.get(datacenter)
        return [network] if network else []

    def resolve_datacenter(self, location: str) -> str:
        """Map a node ``location`` (datacenter or ``zone-N`` alias) to a zone.

        Raises:
            ValidationError: If it is not a datacenter of the target VPC.
        """
        datacenter = self.platform.zone_aliases.get(location, location)
        if datacenter not in self.available_datacenters:
            raise ValidationError(
                f"Location {location!r} does not resolve to a datacenter of "
                f"the target VPC ({', '.join(self.available_datacenters)})."
            )
        return datacenter

    @property
    def default_subnet(self) -> str:
        """Subnet name of the run datacenter ('' when the platform has none)."""
        return self.platform.networks.get(self.zone, "")

    @classmethod
    def from_sources(
        cls,
        cloud_cred: Optional[Mapping[str, Any]],
        custom_config: Optional[Mapping[str, Any]] = None,
        conf_dir: Optional[Path] = None,
        choice_fn: Callable[[Sequence[str]], str] = random.choice,
    ) -> "IbmcConfig":
        """Merge the credentials, the platform file and the custom config.

        Args:
            cloud_cred: Loaded ``--credentials`` mapping.
            custom_config: Parsed ``--custom-config`` values.
            conf_dir: Directory of the platform files (tests).
            choice_fn: Picks the datacenter of the run (tests).

        Raises:
            ValidationError: If a required key is missing or invalid.
        """
        cred = cls._credentials_section(cloud_cred)
        custom = IbmcCustomConfig.from_mapping(custom_config)
        platform = (
            IbmcPlatform.load(custom.vpc, conf_dir) if custom.vpc else IbmcPlatform()
        )

        access_key = str(cred.get("access-key") or "").strip()
        if not _API_KEY_RE.match(access_key):
            raise ValidationError(
                f"access-key in {CREDENTIALS_SECTION} is missing or has an "
                "invalid format."
            )

        service_url = platform.service_url or cred.get("service-url")
        if not service_url:
            raise ValidationError(
                f"service-url is required in {CREDENTIALS_SECTION} "
                "(or service_url in the ibmc platform file)."
            )
        dns_zone_name = platform.dns_zone_name or _optional_text(
            cred.get("zone_name"), "zone_name", _DOMAIN_RE
        )
        vpc_name = platform.vpc_name or _optional_text(
            cred.get("vpc_name"), "vpc_name", _NAME_RE
        )
        for value, label in ((dns_zone_name, "zone_name"), (vpc_name, "vpc_name")):
            if not value:
                raise ValidationError(
                    f"{label} is required in {CREDENTIALS_SECTION} "
                    "(or in the ibmc platform file)."
                )

        datacenters = list(platform.datacenters)
        cred_zone = _optional_text(
            cred.get("zone_id_model_name"), "zone_id_model_name", _NAME_RE
        )
        if not datacenters and cred_zone:
            datacenters = [cred_zone]
        if not datacenters:
            raise ValidationError(
                f"zone_id_model_name is required in {CREDENTIALS_SECTION} "
                "(or datacenters in the ibmc platform file)."
            )

        resource_group_id = _optional_text(
            cred.get("resource_group_id"), "resource_group_id", _ID_RE
        )
        dns_svc_id = _optional_text(cred.get("dns_svc_id"), "dns_svc_id", _ID_RE)
        for value, label in (
            (resource_group_id, "resource_group_id"),
            (dns_svc_id, "dns_svc_id"),
        ):
            if not value:
                raise ValidationError(f"{label} is required in {CREDENTIALS_SECTION}.")

        volume_profile = _optional_text(
            cred.get("volume_profile"), "volume_profile", _NAME_RE
        ) or (
            platform.volume_profile
            or (
                GENERAL_PURPOSE_VOLUME_PROFILE
                if vpc_name == GENERAL_PURPOSE_VPC
                else DEFAULT_VOLUME_PROFILE
            )
        )
        fingerprints = (
            _string_list(
                cred.get("ssh_key_fingerprints"),
                "ssh_key_fingerprints",
                _FINGERPRINT_RE,
            )
            or platform.ssh_key_fingerprints
        )

        return cls(
            access_key=access_key,
            service_url=_https_url(service_url, "service-url"),
            dns_zone_name=dns_zone_name,
            vpc_name=vpc_name,
            zone=choice_fn(datacenters),
            resource_group_id=resource_group_id,
            dns_svc_id=dns_svc_id,
            private_key_path=_expand_path(cred.get("private_key_path")),
            available_datacenters=datacenters,
            platform=platform,
            profile=custom.profile or platform.profile,
            profile_from_cli=bool(custom.profile),
            volume_profile=volume_profile,
            ssh_key_fingerprints=list(fingerprints),
            spawn_interval=custom.spawn_interval,
            max_workers=custom.max_workers,
        )

    @staticmethod
    def _credentials_section(cloud_cred: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        """Return ``globals.ibm-credentials`` after structural checks."""
        if not cloud_cred:
            raise ValidationError("A credentials file is required for ibmc.")
        glbs = cloud_cred.get("globals")
        if not glbs or not isinstance(glbs, dict):
            raise ValidationError("Missing 'globals' section in the credentials file.")
        section = glbs.get(CREDENTIALS_SECTION)
        if not section or not isinstance(section, dict):
            raise ValidationError(
                f"Missing '{CREDENTIALS_SECTION}' section in globals of the "
                "credentials file."
            )
        return dict(section)
