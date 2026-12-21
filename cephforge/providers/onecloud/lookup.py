"""Resolve the image, project and VLAN of a OneCloud deployment.

The values of the credentials, the custom config and the VM configuration are
*preferences*: when the API does not offer a preferred value at the site, the
nearest available one is used and the choice is logged.
"""

import re
from typing import Any, Dict, Iterable, List, Optional

from cephforge.core.exceptions import ValidationError
from cephforge.core.logger import get_logger
from cephforge.providers.onecloud.api import OnecloudApi, OnecloudApiError

logger = get_logger("providers.onecloud.lookup")

# Maps the ``os`` of the VM configuration to the value the images API accepts
# (AIX, CentOS, RedHat, SuSE, Ubuntu, Windows).
OS_NAMES = {
    "rhel": "RedHat",
    "redhat": "RedHat",
    "centos": "CentOS",
    "ubuntu": "Ubuntu",
    "sles": "SuSE",
    "suse": "SuSE",
    "aix": "AIX",
    "windows": "Windows",
}

SITE_ALIASES = {
    "TUC": ("TUC", "TUCSON"),
    "POK": ("POK", "POUGHKEEPSIE"),
    "AUS": ("AUS",),
    "RCH": ("RCH",),
}

_NO_PROXIMITY = 999.0


def api_os_name(os_name: str) -> str:
    """Return the images API spelling of an OS name (default ``RedHat``)."""
    return OS_NAMES.get(os_name.strip().lower(), "RedHat") if os_name else "RedHat"


def _image_id(image: Dict[str, Any]) -> Optional[int]:
    value = image.get("imageid") or image.get("id") or image.get("template_id")
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _image_label(image: Dict[str, Any]) -> str:
    return str(
        image.get("display_name") or image.get("os_release") or image.get("name") or ""
    )


def _is_windows(image: Dict[str, Any]) -> bool:
    text = " ".join(
        [
            _image_label(image),
            str(
                image.get("os")
                or image.get("os_type")
                or image.get("operating_system")
                or ""
            ),
        ]
    ).lower()
    return "windows" in text or "microsoft" in text


def _matches_arch(image: Dict[str, Any], arch: str) -> bool:
    wanted = arch.strip().lower()
    have = str(
        image.get("arch") or image.get("architecture") or image.get("arch_id") or ""
    ).lower()
    if not have:
        return True
    if wanted in ("x86_64", "amd64", "x86-64"):
        return have in ("x86_64", "amd64", "x86-64")
    return wanted in have


def _matches_site(image: Dict[str, Any], site: str) -> bool:
    for key in ("site", "site_id", "sites", "site_ids", "site_name"):
        value = image.get(key)
        if value is None:
            continue
        values = value if isinstance(value, list) else [value]
        for item in values:
            if isinstance(item, str):
                if item.strip().upper() == site:
                    return True
            else:
                # A numeric site id cannot be mapped without the sites API.
                return True
    return False


def _version_number(image: Dict[str, Any]) -> Optional[float]:
    version = image.get("version_id") or image.get("version") or image.get("os_version")
    candidates = [str(version)] if version is not None else []
    candidates.append(_image_label(image))
    for text in candidates:
        match = re.search(r"\d+(?:\.\d+)?", text)
        if match:
            return float(match.group(0))
    return None


def _matches_version(image: Dict[str, Any], version: str) -> bool:
    for key in ("version_id", "version", "os_version"):
        if str(image.get(key) or "").strip() == version:
            return True
    return (
        re.search(rf"(?<![\d.]){re.escape(version)}(?!\d)", _image_label(image))
        is not None
    )


def _by_proximity(images: List[Dict[str, Any]], version: str) -> List[Dict[str, Any]]:
    try:
        target = float(version)
    except ValueError:
        return images

    def distance(image: Dict[str, Any]) -> float:
        number = _version_number(image)
        return abs(number - target) if number is not None else _NO_PROXIMITY

    return sorted(images, key=distance)


def resolve_image(
    api: OnecloudApi,
    site: str,
    preferred: Optional[int] = None,
    arch: str = "",
    os_name: str = "",
    version: str = "",
    exclude: Iterable[int] = (),
) -> int:
    """Return the id of an image available at ``site``.

    Windows images are never used. The preferred id wins when the site offers
    it; otherwise an image of the preferred ``version`` (the closest one when
    none matches) is picked, then the first one listed.

    Raises:
        ValidationError: If no usable image exists.
        OnecloudApiError: If the images cannot be listed and there is no
            preferred image to fall back to.
    """
    excluded = set(exclude)
    usable_preferred = preferred is not None and preferred not in excluded
    try:
        images = api.list_images(site, arch, api_os_name(os_name))
    except OnecloudApiError:
        if usable_preferred:
            logger.warning(
                "Cannot list the images; using the configured image_id %s", preferred
            )
            return int(preferred)  # type: ignore[arg-type]
        raise

    candidates = [i for i in images if not _is_windows(i)]
    if arch:
        candidates = [i for i in candidates if _matches_arch(i, arch)] or candidates
    if site:
        candidates = [i for i in candidates if _matches_site(i, site)] or candidates
    candidates = [
        i
        for i in candidates
        if _image_id(i) is not None and _image_id(i) not in excluded
    ]

    if usable_preferred and any(_image_id(i) == preferred for i in candidates):
        logger.info("Using image_id %s (configured, available at %s)", preferred, site)
        return int(preferred)  # type: ignore[arg-type]
    if preferred is not None and usable_preferred and candidates:
        logger.info(
            "image_id %s is not available at %s; selecting another image",
            preferred,
            site,
        )

    if candidates and version:
        matching = [i for i in candidates if _matches_version(i, version)]
        candidates = matching or _by_proximity(candidates, version)
        if not matching:
            logger.warning(
                "No image of version %s at %s; using the closest", version, site
            )

    if candidates:
        image_id = _image_id(candidates[0])
        logger.info(
            "Using image_id %s at %s (%s)",
            image_id,
            site,
            _image_label(candidates[0])[:50],
        )
        return int(image_id)  # type: ignore[arg-type]

    if usable_preferred:
        return int(preferred)  # type: ignore[arg-type]
    raise ValidationError(
        f"No usable OneCloud image at site {site or '?'}; set image_id in the "
        "VM configuration or the credentials."
    )


def resolve_project(
    api: OnecloudApi, site: str, preferred: Optional[int] = None
) -> int:
    """Return the project id for ``site`` (the preferred one when it exists).

    Raises:
        ValidationError: If no project exists and none is configured.
        OnecloudApiError: If the projects cannot be listed and none is
            configured.
    """
    try:
        projects = api.list_projects(site)
    except OnecloudApiError:
        if preferred is not None:
            logger.warning("Cannot list the projects; using project_id %s", preferred)
            return preferred
        raise

    ids = []
    for project in projects:
        try:
            value = project.get("projectid") or project.get("id")
            if value is None:
                continue
            ids.append(int(value))
        except (TypeError, ValueError):
            continue
    if preferred is not None:
        if preferred in ids or not ids:
            return preferred
        logger.info(
            "project_id %s is not in the list of %s; using another", preferred, site
        )
    if ids:
        logger.info("Using project_id %s at %s", ids[0], site)
        return ids[0]
    raise ValidationError(
        "No OneCloud project available; set project_id in the VM configuration "
        "or the credentials."
    )


def _network_site(network: Dict[str, Any]) -> str:
    value = (
        network.get("site")
        or network.get("site_name")
        or network.get("site_id")
        or network.get("identifier")
        or network.get("location")
    )
    if isinstance(value, dict):
        value = value.get("identifier") or value.get("name")
    text = str(value or "").strip().upper()
    for code, aliases in SITE_ALIASES.items():
        if any(text == alias or text.startswith(alias) for alias in aliases):
            return code
    return text


def _network_list(data: Any, site: str) -> List[Dict[str, Any]]:
    networks = data.get("data", data) if isinstance(data, dict) else data
    if isinstance(networks, dict):
        entry = networks.get(site) or networks.get(site.lower())
        if isinstance(entry, dict):
            entry = entry.get("networks", entry.get("vlans", []))
        networks = entry
    if not isinstance(networks, list):
        return []
    return [n for n in networks if isinstance(n, dict)]


def resolve_vlan(
    api: OnecloudApi, site: str, preferred: Optional[int] = None
) -> Optional[int]:
    """Return the VLAN to deploy on, or None to let the API use its default.

    The preferred VLAN is used when ``site`` offers it, else the lowest one of
    the site. None is returned when the networks cannot be read or have no
    VLAN ids (the portal then uses its default network).
    """
    if not site:
        return preferred
    try:
        networks = _network_list(api.list_networks(site), site)
    except OnecloudApiError:
        logger.warning("Cannot list the networks of %s; omitting the VLAN", site)
        return None

    vlans = set()
    for network in networks:
        raw = network.get("vlan")
        if raw is None:
            raw = network.get("VLAN", network.get("vlan_id"))
        if raw is None:
            continue
        try:
            vlan = int(raw)
        except (TypeError, ValueError):
            continue
        if _network_site(network) == site:
            vlans.add(vlan)

    if not vlans:
        logger.info("No VLAN ids for %s; omitting the VLAN (default network)", site)
        return None
    if preferred in vlans:
        return preferred
    chosen = min(vlans)
    if preferred is not None:
        logger.info("VLAN %s is not available at %s; using %s", preferred, site, chosen)
    return chosen
