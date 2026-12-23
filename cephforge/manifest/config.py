"""Configuration of the manifest tool: the manifest repository and its access.

The optional YAML file (``--config`` or ``~/.cephforge.yaml``) has a
``manifest`` mapping::

    manifest:
      url: https://raw.githubusercontent.com/ibmstorage/qe-ceph-manifest
      ref: main
      token: sample-manifest-token
      # or token_env: QE_CEPH_MANIFEST_TOKEN
      releases:
        community: [main, squid]

The access token may be supplied directly via ``token`` or via ``token_env``
naming the environment variable that holds it. Other top-level keys are ignored.
"""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from cephforge.core.config import (
    DEFAULT_CONFIG_FILE,
    load_yaml_mapping,
    resolve_config_path,
)
from cephforge.core.exceptions import ValidationError
from cephforge.manifest.models import FLAVORS, KNOWN_RELEASES, NAME_RE

DEFAULT_URL = "https://raw.githubusercontent.com/ibmstorage/qe-ceph-manifest"
DEFAULT_REF = "main"

__all__ = [
    "DEFAULT_CONFIG_FILE",
    "DEFAULT_REF",
    "DEFAULT_URL",
    "ManifestConfig",
    "load_config",
    "parse_config",
]

_KEYS = {"url", "ref", "token", "token_env", "releases"}
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")


@dataclass(frozen=True)
class ManifestConfig:
    """Where and how the manifest files are read.

    Attributes:
        url: Base URL of the raw files (https, no credentials).
        ref: Branch or tag appended to ``url``.
        token: Access token sent as a Bearer header; empty for anonymous
            access. Never shown in ``repr`` or messages.
        releases: Per flavor override of ``KNOWN_RELEASES``.
    """

    url: str = DEFAULT_URL
    ref: str = DEFAULT_REF
    token: str = field(default="", repr=False)
    releases: Mapping[str, Tuple[str, ...]] = field(default_factory=dict)

    def releases_for(self, flavor: str) -> Tuple[str, ...]:
        """Return the releases tried for ``flavor`` when none is requested."""
        return tuple(self.releases.get(flavor) or KNOWN_RELEASES[flavor])


def _validate_url(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise ValidationError("manifest.url must be a non-empty string.")
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname:
        raise ValidationError("manifest.url must be an https URL.")
    if parts.username or parts.password:
        raise ValidationError(
            "manifest.url must not contain credentials; use manifest.token_env."
        )
    if parts.query or parts.fragment:
        raise ValidationError("manifest.url must not have a query or a fragment.")
    return value.rstrip("/")


def _validate_ref(value: Any) -> str:
    if not isinstance(value, str) or not _REF_RE.match(value) or ".." in value:
        raise ValidationError(
            "manifest.ref must be a branch or tag name of letters, digits, "
            "'.', '_', '-' and '/'."
        )
    return value.strip("/")


def _resolve_token(section: Mapping[str, Any], environ: Mapping[str, str]) -> str:
    direct = section.get("token")
    if direct is not None:
        if not isinstance(direct, str) or not direct.strip():
            raise ValidationError("manifest.token must be a non-empty string.")
        return direct.strip()
    value = section.get("token_env")
    if value is None:
        return ""
    if not isinstance(value, str) or not _ENV_NAME_RE.match(value):
        raise ValidationError(
            "manifest.token_env must be the name of an environment variable."
        )
    token = environ.get(value, "")
    if not token:
        raise ValidationError(
            f"The environment variable {value} named by manifest.token_env is not set."
        )
    return token


def _validate_releases(value: Any) -> Dict[str, Tuple[str, ...]]:
    if not isinstance(value, dict):
        raise ValidationError("manifest.releases must be a mapping of flavors.")
    result: Dict[str, Tuple[str, ...]] = {}
    for flavor, names in value.items():
        if flavor not in FLAVORS:
            supported = ", ".join(FLAVORS)
            raise ValidationError(
                f"manifest.releases has an unknown flavor. Supported: {supported}."
            )
        if (
            not isinstance(names, list)
            or not names
            or not all(isinstance(name, str) and NAME_RE.match(name) for name in names)
        ):
            raise ValidationError(
                f"manifest.releases.{flavor} must be a non-empty list of release "
                "names (letters, digits, '.', '_' and '-')."
            )
        result[flavor] = tuple(names)
    return result


def parse_config(
    data: Mapping[str, Any], environ: Optional[Mapping[str, str]] = None
) -> ManifestConfig:
    """Validate the content of a config file and return the settings.

    Raises:
        ValidationError: On an invalid value, an unknown ``manifest`` key or a
            ``token_env`` variable that is not set. Values are not echoed.
    """
    environ = os.environ if environ is None else environ
    section = data.get("manifest")
    if section is None:
        return ManifestConfig()
    if not isinstance(section, dict):
        raise ValidationError("manifest must be a mapping.")
    if set(section) - _KEYS:
        supported = ", ".join(sorted(_KEYS))
        raise ValidationError(f"manifest has an unknown key. Supported: {supported}.")

    return ManifestConfig(
        url=_validate_url(section.get("url", DEFAULT_URL)),
        ref=_validate_ref(section.get("ref", DEFAULT_REF)),
        token=_resolve_token(section, environ),
        releases=_validate_releases(section.get("releases", {})),
    )


def load_config(
    path: Optional[Any] = None,
    environ: Optional[Mapping[str, str]] = None,
    default_file: Optional[Path] = None,
) -> ManifestConfig:
    """Load the manifest settings using unified configuration resolution.

    Args:
        path: ``--config`` file; it must exist if given.
        environ: Environment holding the token (default ``os.environ``).
        default_file: File used without ``path`` if it exists (default
            ``~/.cephforge.yaml``); without any file the defaults apply.
    """
    env = os.environ if environ is None else environ
    resolved = resolve_config_path(path, env, default_file=default_file)
    if resolved is not None:
        return parse_config(load_yaml_mapping(resolved, "--config"), env)
    return ManifestConfig()
