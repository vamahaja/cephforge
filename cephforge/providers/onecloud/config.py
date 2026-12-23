"""Credentials and ``--custom-config`` of the onecloud provider.

Two inputs are merged into one :class:`OnecloudConfig`:

``provider.onecloud`` of ``--config`` / ``--credentials``
    ``api_key`` and ``base_url`` (required), ``username``, ``password``,
    ``ssh_user``, the SSH key paths (``private_key_path``, ``bootstrap_key_path``)
    with their passwords and optional deployment defaults (``site``,
    ``project_id``, ``group_id``, ``default_vlan``, ``default_image_id``,
    ``default_resources``, ``default_arch``) and ``ca_cert_path``.
``--custom-config``
    ``onecloud_site``, ``onecloud_project_id``, ``onecloud_group_id``,
    ``onecloud_vlan``, ``onecloud_image_id`` and ``onecloud_resources``.

The deployment values are resolved as ``--custom-config`` > credentials >
VM configuration (``instance.create``) > built-in default; the last two steps
are applied in :mod:`cephforge.providers.onecloud.plan`.

The TLS certificate of the API is always verified (``ca_cert_path`` adds a CA
bundle for a private CA). All problems raise
:class:`~cephforge.core.exceptions.ValidationError`; messages never contain
credential values.
"""

import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional
from urllib.parse import urlsplit

from cephforge.core.exceptions import ValidationError

DEFAULT_SSH_USER = "onecloud-user"
MAX_ID = 2**31 - 1

_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{16,8192}$")
_SITE_RE = re.compile(r"^[A-Za-z]{2,16}$")
_RESOURCES_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
_ARCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,15}$")
_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")


def parse_id(value: Any, label: str) -> int:
    """Return ``value`` as a positive id (an int or a string of digits)."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, str))
        or not re.fullmatch(r"[0-9]{1,10}", str(value).strip())
        or not 1 <= int(str(value).strip()) <= MAX_ID
    ):
        raise ValidationError(f"Invalid {label} in the onecloud configuration.")
    return int(str(value).strip())


def _optional_id(value: Any, label: str) -> Optional[int]:
    if value is None or value == "":
        return None
    return parse_id(value, label)


def _optional_text(value: Any, label: str, pattern: "re.Pattern[str]") -> str:
    """Return ``value`` as str when it matches ``pattern`` ('' when unset)."""
    if value is None or value == "":
        return ""
    text = str(value).strip()
    if not pattern.match(text):
        raise ValidationError(f"Invalid {label} in the onecloud configuration.")
    return text


def parse_site(value: Any, label: str = "site") -> str:
    """Return the upper-case site code ('' when unset)."""
    return _optional_text(value, label, _SITE_RE).upper()


def parse_resources(value: Any, label: str = "resources") -> str:
    """Return the resource profile name ('' when unset)."""
    return _optional_text(value, label, _RESOURCES_RE).lower()


def parse_arch(value: Any, label: str = "arch") -> str:
    """Return the architecture ('' when unset)."""
    return _optional_text(value, label, _ARCH_RE).lower()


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
            f"{label} in the onecloud configuration must be an https URL."
        )
    return url


def _expand_path(value: Any) -> str:
    """Return a stripped path with ``~`` expanded ('' when unset)."""
    if not value:
        return ""
    return os.path.expanduser(str(value).strip())


@dataclass(frozen=True)
class OnecloudCustomConfig:
    """The ``onecloud_*`` keys of ``--custom-config`` (unset = empty/None)."""

    site: str = ""
    project_id: Optional[int] = None
    group_id: Optional[int] = None
    vlan: Optional[int] = None
    image_id: Optional[int] = None
    resources: str = ""

    @classmethod
    def from_mapping(
        cls, overrides: Optional[Mapping[str, Any]]
    ) -> "OnecloudCustomConfig":
        """Parse the custom-config mapping; other keys are ignored."""
        overrides = overrides or {}
        return cls(
            site=parse_site(overrides.get("onecloud_site"), "onecloud_site"),
            project_id=_optional_id(
                overrides.get("onecloud_project_id"), "onecloud_project_id"
            ),
            group_id=_optional_id(
                overrides.get("onecloud_group_id"), "onecloud_group_id"
            ),
            vlan=_optional_id(overrides.get("onecloud_vlan"), "onecloud_vlan"),
            image_id=_optional_id(
                overrides.get("onecloud_image_id"), "onecloud_image_id"
            ),
            resources=parse_resources(
                overrides.get("onecloud_resources"), "onecloud_resources"
            ),
        )


@dataclass(frozen=True)
class OnecloudConfig:
    """Resolved credentials and deployment overrides of one onecloud run.

    The secrets (``api_key`` and the passwords) never appear in ``repr``. The
    deployment fields are empty/None when neither the credentials nor the
    custom config set them.
    """

    api_key: str = field(repr=False)
    base_url: str
    username: str = ""
    password: str = field(default="", repr=False)
    ssh_user: str = DEFAULT_SSH_USER
    private_key_path: str = ""
    private_key_password: str = field(default="", repr=False)
    bootstrap_key_path: str = ""
    bootstrap_key_password: str = field(default="", repr=False)
    ca_cert_path: str = ""
    site: str = ""
    project_id: Optional[int] = None
    group_id: Optional[int] = None
    vlan: Optional[int] = None
    image_id: Optional[int] = None
    resources: str = ""
    arch: str = ""

    @classmethod
    def from_sources(
        cls,
        cloud_cred: Optional[Mapping[str, Any]],
        custom_config: Optional[Mapping[str, Any]] = None,
    ) -> "OnecloudConfig":
        """Merge the credentials and the custom config.

        Raises:
            ValidationError: If a required key is missing or invalid.
        """
        cred = cls._credentials_section(cloud_cred)
        custom = OnecloudCustomConfig.from_mapping(custom_config)

        api_key = str(cred.get("api_key") or "").strip()
        if not _TOKEN_RE.match(api_key):
            raise ValidationError(
                "api_key in provider.onecloud is missing or has an invalid format."
            )
        if not cred.get("base_url"):
            raise ValidationError("base_url is required in provider.onecloud.")

        return cls(
            api_key=api_key,
            base_url=_https_url(cred.get("base_url"), "base_url"),
            username=str(cred.get("username") or ""),
            password=str(cred.get("password") or ""),
            ssh_user=_optional_text(cred.get("ssh_user"), "ssh_user", _USER_RE)
            or DEFAULT_SSH_USER,
            private_key_path=_expand_path(cred.get("private_key_path")),
            private_key_password=str(cred.get("private_key_password") or ""),
            bootstrap_key_path=_expand_path(cred.get("bootstrap_key_path")),
            bootstrap_key_password=str(cred.get("bootstrap_key_password") or ""),
            ca_cert_path=_expand_path(cred.get("ca_cert_path")),
            site=custom.site or parse_site(cred.get("site"), "site"),
            project_id=custom.project_id
            or _optional_id(cred.get("project_id"), "project_id"),
            group_id=custom.group_id or _optional_id(cred.get("group_id"), "group_id"),
            vlan=custom.vlan or _optional_id(cred.get("default_vlan"), "default_vlan"),
            image_id=custom.image_id
            or _optional_id(cred.get("default_image_id"), "default_image_id"),
            resources=custom.resources
            or parse_resources(cred.get("default_resources"), "default_resources"),
            arch=parse_arch(cred.get("default_arch"), "default_arch"),
        )

    @staticmethod
    def _credentials_section(
        cloud_cred: Optional[Mapping[str, Any]],
    ) -> Dict[str, Any]:
        """Return ``provider.onecloud`` after structural checks."""
        if not cloud_cred:
            raise ValidationError(
                "A configuration or credentials source is required for onecloud."
            )
        prov = cloud_cred.get("provider")
        if not prov or not isinstance(prov, dict):
            raise ValidationError("Missing 'provider' section in configuration.")
        section = prov.get("onecloud")
        if not section or not isinstance(section, dict):
            raise ValidationError(
                "Missing 'provider.onecloud' section in configuration."
            )
        return dict(section)
