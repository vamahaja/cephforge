"""Resolve the Ceph build to deploy: repository URL and Ceph base image.

The build comes from the ``qe-ceph-manifest`` repository (``--flavor``,
``--release``, ``--build``, ``--datacenter`` and the OS of ``--os-conf``) or
from the direct overrides ``--ceph-repo-url`` and ``--ceph-base-image``. When
both overrides are given the manifest is not contacted.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional
from urllib.parse import urlsplit

from cephforge.core.config import IMAGE_REF_RE
from cephforge.core.exceptions import ValidationError
from cephforge.core.logger import get_logger
from cephforge.manifest import BuildRecord, list_builds
from cephforge.manifest.config import parse_config
from cephforge.manifest.models import FLAVORS

log = get_logger("build")

DEFAULT_DATACENTER = "default"
BASE_IMAGE_KEY = "ceph-base"
RELEASED_BUILD = "released"


@dataclass(frozen=True)
class BuildInputs:
    """The validated build options of the command line.

    Attributes:
        flavor: ``community``, ``redhat`` or ``ibm``.
        release: Manifest release, e.g. ``9.1`` (None with both overrides).
        build: Manifest build, e.g. ``latest`` (None with both overrides).
        datacenter: Repository datacenter (default: ``default``).
        ceph_repo_url: Direct override of the Ceph repository URL.
        ceph_base_image: Direct override of the Ceph base image.
    """

    flavor: str = "redhat"
    release: Optional[str] = None
    build: Optional[str] = None
    datacenter: Optional[str] = None
    ceph_repo_url: Optional[str] = None
    ceph_base_image: Optional[str] = None


@dataclass(frozen=True)
class ResolvedBuild:
    """The build to deploy.

    Attributes:
        flavor: ``community``, ``redhat`` or ``ibm``.
        release: Release of the build; None when both overrides are used
            without ``--release``.
        ceph_repo_url: Ceph repository URL (https).
        ceph_base_image: Ceph container image.
        ceph_version: Ceph NVR of the manifest record ("" with both overrides).
        images: Other images of the manifest record, ``{name: image}``
            (without ``ceph-base``). Empty for ``released`` builds, which use
            the default images of the Ceph release.
    """

    flavor: str
    release: Optional[str]
    ceph_repo_url: str
    ceph_base_image: str
    ceph_version: str = ""
    images: Mapping[str, str] = field(default_factory=dict)


def validate_repo_url(value: str, option: str = "--ceph-repo-url") -> str:
    """Return ``value`` if it is an https URL without credentials.

    Raises:
        ValidationError: Otherwise; the value is not echoed.
    """
    error = ValidationError(
        f"{option} must be an https URL without credentials, a query or a fragment."
    )
    try:
        parts = urlsplit(value)
    except ValueError:
        raise error from None
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or any(char.isspace() or ord(char) < 32 for char in value)
    ):
        raise error
    return value


def validate_image(value: str, option: str = "--ceph-base-image") -> str:
    """Return ``value`` if it looks like a container image reference."""
    if not IMAGE_REF_RE.match(value):
        raise ValidationError(f"{option} contains unsupported characters.")
    return value


def build_inputs_from_args(args: Any) -> BuildInputs:
    """Validate the build arguments of the command line.

    Raises:
        ValidationError: When a value is malformed, or ``--release`` and
            ``--build`` are missing although the manifest is needed.
    """
    flavor = args.flavor
    if flavor not in FLAVORS:
        raise ValidationError(f"Unsupported --flavor. Supported: {', '.join(FLAVORS)}.")
    repo_url = args.ceph_repo_url
    image = args.ceph_base_image
    if repo_url is not None:
        validate_repo_url(repo_url)
    if image is not None:
        validate_image(image)
    if (repo_url is None or image is None) and not (args.release and args.build):
        raise ValidationError(
            "--release and --build are required unless both --ceph-repo-url "
            "and --ceph-base-image are given."
        )
    return BuildInputs(
        flavor=flavor,
        release=args.release,
        build=args.build,
        datacenter=args.datacenter,
        ceph_repo_url=repo_url,
        ceph_base_image=image,
    )


def _describe_filters(inputs: BuildInputs, os_key: str) -> str:
    parts = [
        f"flavor={inputs.flavor}",
        f"release={inputs.release}",
        f"build={inputs.build}",
        f"os={os_key}",
    ]
    if inputs.datacenter:
        parts.append(f"datacenter={inputs.datacenter}")
    return " ".join(parts)


def _select_record(
    records: List[BuildRecord], inputs: BuildInputs, os_key: str
) -> BuildRecord:
    """Return the only matching record; fail with a clear message otherwise."""
    filters = _describe_filters(inputs, os_key)
    if not records:
        raise ValidationError(
            f"No build matches {filters}. Check the values with "
            "'cephforge manifest list'."
        )
    if len(records) > 1:
        found = ", ".join(f"{rec.release}/{rec.build}" for rec in records)
        raise ValidationError(
            f"{len(records)} builds match {filters}: {found}. Narrow the "
            "filters with --release, --build or --datacenter."
        )
    return records[0]


def resolve_build(
    inputs: BuildInputs,
    os_key: str,
    config: Optional[Mapping[str, Any]] = None,
    session: Optional[Any] = None,
) -> ResolvedBuild:
    """Resolve the repository URL and the Ceph base image of the build.

    Args:
        inputs: The validated build options.
        os_key: OS key of ``--os-conf``, e.g. ``rhel-9``.
        config: The merged ``--config`` and ``--credentials`` settings (the
            ``manifest`` section holds the repository, ref and token).
        session: HTTP session of the manifest client (tests).

    Raises:
        ValidationError: When no build or several builds match, or the build
            has no repository or image for the OS and datacenter.
        ManifestError: When the manifest cannot be read.
    """
    if inputs.ceph_repo_url and inputs.ceph_base_image:
        log.info("Using --ceph-repo-url and --ceph-base-image; manifest not read")
        return ResolvedBuild(
            flavor=inputs.flavor,
            release=inputs.release,
            ceph_repo_url=inputs.ceph_repo_url,
            ceph_base_image=inputs.ceph_base_image,
        )

    # An explicit repository URL replaces the repository of the record, so the
    # OS and datacenter must not select records by their repositories.
    by_repository = inputs.ceph_repo_url is None
    result = list_builds(
        parse_config(config or {}),
        inputs.flavor,
        release=inputs.release,
        build=inputs.build,
        os_name=os_key if by_repository else None,
        datacenter=inputs.datacenter if by_repository else None,
        session=session,
    )
    record = _select_record(result.records, inputs, os_key)

    repo_url = inputs.ceph_repo_url
    if not repo_url:
        datacenter = inputs.datacenter or DEFAULT_DATACENTER
        repo_url = record.repositories.get(datacenter, {}).get(os_key)
        if not repo_url:
            raise ValidationError(
                f"The build {record.release}/{record.build} has no repository "
                f"for os={os_key} in datacenter {datacenter}. Pass --datacenter "
                "or --ceph-repo-url."
            )
        validate_repo_url(repo_url, "The manifest repository URL")

    images: Dict[str, str] = dict(record.images)
    manifest_image = images.pop(BASE_IMAGE_KEY, None)
    if record.build == RELEASED_BUILD:
        images = {}
    image = inputs.ceph_base_image or manifest_image
    if not image:
        raise ValidationError(
            f"The build {record.release}/{record.build} has no {BASE_IMAGE_KEY} "
            "image. Pass --ceph-base-image."
        )
    validate_image(image, "The manifest Ceph base image")

    log.info(
        "Resolved build %s/%s (%s %s)",
        record.release,
        record.build,
        record.flavor,
        record.ceph_version,
    )
    return ResolvedBuild(
        flavor=record.flavor,
        release=record.release,
        ceph_repo_url=repo_url,
        ceph_base_image=image,
        ceph_version=record.ceph_version,
        images=images,
    )
