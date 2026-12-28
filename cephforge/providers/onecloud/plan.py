"""VM configuration, topology and per-node plan of the onecloud provider.

The values shared by all nodes (site, project, group, VLAN, image, resource
profile, architecture) form a :class:`Deployment`; the per-node values (name,
extra data disks) are :class:`NodeSpec` entries.

Precedence of the deployment values:

* ``--custom-config`` ``onecloud_*`` > ``onecloud-credentials`` >
  ``instance.create`` of the VM configuration > built-in default;
* image: ``image_id`` / ``imageID``; project: ``projectID`` / ``project_id``;
  group: ``groupID``; VLAN: ``VLAN``; ``resources``, ``arch``, ``site`` and
  ``os`` keep their name. ``version_id`` of the VM configuration is the
  preferred image version.

OneCloud ignores cloud-init user data, so ``instance.setup`` and the node
``cloud-data`` are not used.
"""

import re
from dataclasses import dataclass, field
from typing import Any, List, Mapping, Optional

from cephforge.core.exceptions import ValidationError
from cephforge.core.logger import get_logger
from cephforge.core.models import RolesContainer
from cephforge.providers.common import cluster_nodes
from cephforge.providers.onecloud.config import (
    OnecloudConfig,
    parse_arch,
    parse_id,
    parse_resources,
    parse_site,
)

logger = get_logger("providers.onecloud.plan")

DEFAULT_SITE = "POK"
DEFAULT_GROUP_ID = 1
DEFAULT_RESOURCES = "small"
DEFAULT_ARCH = "x86_64"
DEFAULT_OS = "RedHat"

# The API accepts the architecture only for these; x86_64 is its default.
EXPLICIT_ARCHS = ("s390x", "ppc64le")

# Maximum length of a VM name (alphanumeric and hyphens only).
VM_NAME_MAX = 25
CLUSTER_NAME_MAX = 64

# Roles whose nodes get no extra data disks.
SKIP_DISK_ROLES = ("win-iscsi-clients",)

_NODE_KEY_RE = re.compile(r"^node(\d+)$")
_NAME_PART_RE = re.compile(r"[^A-Za-z0-9-]+")
_OS_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 _-]{0,31}$")
_VERSION_RE = re.compile(r"^[0-9]{1,3}(\.[0-9]{1,3}){0,2}$")
MAX_VOLUMES = 32
MAX_DISK_SIZE_GB = 16000


@dataclass(frozen=True)
class Deployment:
    """Run-wide parameters of the ``POST /clusters`` request.

    ``vlan`` and ``image_id`` are preferences: the API lookup may replace them.
    """

    site: str
    group_id: int
    resources: str
    arch: str
    os_name: str
    project_id: Optional[int] = None
    vlan: Optional[int] = None
    image_id: Optional[int] = None
    version: str = ""


@dataclass
class NodeSpec:
    """Everything needed to create one VM (no secrets in ``repr``)."""

    node_key: str
    node_id: str
    vm_name: str
    roles: RolesContainer
    disk_sizes: List[int] = field(default_factory=list)

    def __repr__(self) -> str:
        return f"node {self.node_key}"


def cluster_section(cluster_conf: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return the ``ceph-cluster`` mapping from either accepted shape."""
    section = cluster_conf.get("ceph-cluster", cluster_conf)
    if not isinstance(section, Mapping):
        raise ValidationError("The ceph-cluster section must be a mapping.")
    return section


def node_keys(ceph_cluster: Mapping[str, Any]) -> List[str]:
    """Return every ``nodeN`` key in numeric order (not capped at node99)."""
    nodes = cluster_nodes(ceph_cluster)
    keys = [key for key in nodes if isinstance(key, str) and _NODE_KEY_RE.match(key)]
    return sorted(keys, key=lambda key: int(key[4:]))


def _name_part(value: Any) -> str:
    part = _NAME_PART_RE.sub("-", str(value)).strip("-")
    return re.sub(r"-{2,}", "-", part)


def generate_vm_name(
    run_id: str, node_key: str, instances_name: Optional[str] = None
) -> str:
    """Return the VM name (at most :data:`VM_NAME_MAX` characters).

    In order of preference: ``ci-<instances_name>-<run_id>-node<N>``,
    ``ci-<instances_name>-node<N>`` and ``ci-<run_id>-node<N>`` (cut to the
    limit as a last resort).
    """
    number = "".join(c for c in node_key if c.isdigit()) or "0"
    run_part = _name_part(run_id)
    inst = _name_part(instances_name) if instances_name else ""
    if inst:
        for candidate in (
            f"ci-{inst}-{run_part}-node{number}",
            f"ci-{inst}-node{number}",
        ):
            if len(candidate) <= VM_NAME_MAX:
                return candidate
    return f"ci-{run_part}-node{number}"[:VM_NAME_MAX]


def generate_cluster_name(
    cluster_name: str, instances_name: Optional[str], run_id: str
) -> str:
    """Return the name of the OneCloud cluster (the group of VMs)."""
    parts = [_name_part(cluster_name or "ceph")]
    if instances_name:
        parts.append(_name_part(instances_name))
    parts.append(_name_part(run_id))
    return "-".join(part for part in parts if part)[:CLUSTER_NAME_MAX]


def cluster_run_id(
    name: str, cluster_name: str, instances_name: Optional[str]
) -> Optional[str]:
    """Return the run id of a cluster name made by this tool, else None.

    That is ``<cluster>[-<env>]-<run id>`` as built by
    :func:`generate_cluster_name`; the run id is letters and digits only, so
    the cluster of another env that merely starts with the same words (for
    example env ``a-b`` for env ``a``) does not match.
    """
    parts = [_name_part(cluster_name or "ceph")]
    if instances_name:
        parts.append(_name_part(instances_name))
    prefix = "-".join(part for part in parts if part) + "-"
    run_id = name[len(prefix) :]
    if name.startswith(prefix) and re.fullmatch(r"[A-Za-z0-9]+", run_id):
        return run_id
    return None


def cluster_name_matches(
    name: str, cluster_name: str, instances_name: Optional[str]
) -> bool:
    """Return True when ``name`` is a cluster name made by this tool."""
    return cluster_run_id(name, cluster_name, instances_name) is not None


def _create_section(vm_conf: Optional[Mapping[str, Any]]) -> Mapping[str, Any]:
    if not vm_conf:
        raise ValidationError("A VM configuration is required for onecloud.")
    instance = vm_conf.get("instance")
    if not isinstance(instance, Mapping):
        raise ValidationError(
            "The VM configuration does not have the instance section."
        )
    create = instance.get("create")
    if not isinstance(create, Mapping) or not create:
        raise ValidationError(
            "The VM configuration does not have the instance create section."
        )
    return create


def _first(create: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        value = create.get(key)
        if value is not None and value != "":
            return value
    return None


def validate_vm_conf(
    vm_conf: Optional[Mapping[str, Any]], config: OnecloudConfig
) -> Deployment:
    """Validate the VM configuration and derive the run-wide parameters.

    Raises:
        ValidationError: If the VM configuration has no create section or a
            value is invalid.
    """
    create = _create_section(vm_conf)

    def optional_id(label: str, *keys: str) -> Optional[int]:
        value = _first(create, *keys)
        return parse_id(value, f"VM configuration {label}") if value else None

    os_name = str(create.get("os") or DEFAULT_OS).strip()
    if not _OS_RE.match(os_name):
        raise ValidationError("Invalid os in the onecloud VM configuration.")
    version = str((vm_conf or {}).get("version_id") or "").strip()
    if version and not _VERSION_RE.match(version):
        raise ValidationError("Invalid version_id in the onecloud VM configuration.")

    return Deployment(
        site=config.site
        or parse_site(create.get("site"), "VM configuration site")
        or DEFAULT_SITE,
        group_id=config.group_id
        or optional_id("groupID", "groupID", "group_id")
        or DEFAULT_GROUP_ID,
        resources=config.resources
        or parse_resources(create.get("resources"), "VM configuration resources")
        or DEFAULT_RESOURCES,
        arch=config.arch
        or parse_arch(create.get("arch"), "VM configuration arch")
        or DEFAULT_ARCH,
        os_name=os_name,
        project_id=config.project_id
        or optional_id("projectID", "projectID", "project_id"),
        vlan=config.vlan or optional_id("VLAN", "VLAN", "vlan"),
        image_id=config.image_id or optional_id("image_id", "image_id", "imageID"),
        version=version,
    )


def _positive_int(value: Any, label: str, maximum: int, node_key: str) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        number = -1
    if not 0 <= number <= maximum:
        raise ValidationError(
            f"{node_key}: {label} must be an integer from 0 to {maximum}."
        )
    return number


def build_specs(
    ceph_cluster: Mapping[str, Any],
    run_id: str,
    instances_name: Optional[str],
) -> List[NodeSpec]:
    """Return one :class:`NodeSpec` per ``nodeN`` entry, in numeric order.

    Extra data disks come from ``no-of-volumes`` and ``disk-size``; nodes with
    a role of :data:`SKIP_DISK_ROLES` get none.

    Raises:
        ValidationError: If the topology has no nodes, a node entry is
            invalid or two nodes would get the same VM name.
    """
    nodes = cluster_nodes(ceph_cluster)
    keys = node_keys(ceph_cluster)
    if not keys:
        raise ValidationError("The ceph-cluster section defines no nodes.")

    specs: List[NodeSpec] = []
    for node_key in keys:
        node_dict = nodes.get(node_key)
        if not isinstance(node_dict, Mapping):
            raise ValidationError(f"{node_key} must be a mapping.")

        roles = RolesContainer(node_dict.get("role"))
        sizes: List[int] = []
        count = _positive_int(
            node_dict.get("no-of-volumes") or 0, "no-of-volumes", MAX_VOLUMES, node_key
        )
        if count and not any(role in roles for role in SKIP_DISK_ROLES):
            size = _positive_int(
                node_dict.get("disk-size"), "disk-size", MAX_DISK_SIZE_GB, node_key
            )
            if not size:
                raise ValidationError(
                    f"{node_key}: disk-size is required with volumes."
                )
            sizes = [size] * count

        specs.append(
            NodeSpec(
                node_key=node_key,
                node_id=str(node_dict.get("id") or node_key),
                vm_name=generate_vm_name(run_id, node_key, instances_name),
                roles=roles,
                disk_sizes=sizes,
            )
        )

    names = [spec.vm_name for spec in specs]
    if len(set(names)) != len(names):
        raise ValidationError("The node keys do not give unique VM names.")
    return specs
