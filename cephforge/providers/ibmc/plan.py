"""VM configuration, cluster-conf and per-node placement of the ibmc provider.

The values shared by all nodes come from the platform/credentials/VM
configuration, the per-node values (image, volumes, location, flavor,
cloud-data) from the ``nodeN`` entries of the cluster conf.

Precedence:

* image: node ``image-name`` mapping (``ibmc`` key) > cluster ``image-name`` >
  ``instance.create.image-name`` of the VM configuration;
* subnet, SSH key name, security group: platform file > VM configuration
  (``network_name``, ``private_key``, ``group_access``);
* profile: ``ibmc_profile`` > node ``flavor`` > platform ``profile`` >
  VM configuration ``profile``;
* user data: node ``cloud-data`` > ``instance.setup`` of the VM configuration.
"""

import re
from dataclasses import dataclass, field
from typing import Any, List, Mapping, Optional

from cephforge.core.exceptions import ValidationError
from cephforge.core.logger import get_logger
from cephforge.core.models import RolesContainer
from cephforge.providers.common import cluster_nodes, generate_node_name
from cephforge.providers.ibmc.config import IbmcConfig, validate_name

logger = get_logger("providers.ibmc.plan")

CLOUD = "ibmc"
_NODE_KEY_RE = re.compile(r"^node(\d+)$")
MAX_VOLUMES = 32
MAX_DISK_SIZE_GB = 16000


@dataclass(frozen=True)
class VmConfParams:
    """Run-wide create parameters taken from the VM configuration.

    VM configuration values are only fallbacks of the platform file. ``cloud_data``
    is the cloud-init user data (never shown in ``repr``).
    """

    image_name: str
    subnet_name: str = ""
    key_name: str = ""
    security_group: str = ""
    profile: str = ""
    cloud_data: str = field(default="", repr=False)


@dataclass
class NodeSpec:
    """Everything needed to create one instance (no secrets in ``repr``)."""

    node_key: str
    node_id: str
    node_name: str
    roles: RolesContainer
    image_name: str
    profile: str
    subnet_name: str
    zone: str
    key_name: str
    security_group: str
    no_of_volumes: int
    disk_size: int
    cloud_data: str = field(default="", repr=False)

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


def _per_cloud(value: Any) -> Any:
    """Return the ``ibmc`` entry of an environment-agnostic mapping."""
    if isinstance(value, Mapping):
        return value.get(CLOUD)
    return value


def validate_vm_conf(
    vm_conf: Optional[Mapping[str, Any]],
    ceph_cluster: Mapping[str, Any],
    config: IbmcConfig,
) -> VmConfParams:
    """Validate the VM configuration and derive the run-wide parameters.

    Raises:
        ValidationError: If the VM configuration is missing, has no image name or a
            value is invalid, or a required value is found nowhere.
    """
    if not vm_conf:
        raise ValidationError("A VM configuration is required for ibmc provisioning.")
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

    image_name = _per_cloud(ceph_cluster.get("image-name")) or create.get("image-name")
    if not image_name:
        raise ValidationError(
            "ibmc create: image-name is required in the VM configuration or the "
            "cluster conf."
        )

    def optional(key: str) -> str:
        value = create.get(key)
        return validate_name(value, f"VM configuration {key}") if value else ""

    params = VmConfParams(
        image_name=validate_name(image_name, "image-name"),
        subnet_name=optional("network_name"),
        key_name=optional("private_key"),
        security_group=optional("group_access"),
        profile=optional("profile"),
        cloud_data=str(instance.get("setup") or ""),
    )
    for value, label in (
        (config.platform.private_key or params.key_name, "private_key"),
        (config.platform.security_group or params.security_group, "group_access"),
        (config.profile or params.profile, "profile"),
    ):
        if not value:
            raise ValidationError(
                f"ibmc create: {label} is required in the ibmc platform file "
                "or the VM configuration."
            )
    if not config.default_subnet and not params.subnet_name:
        raise ValidationError(
            "ibmc create: network_name is required in the VM configuration when the "
            "ibmc platform file has no subnet for the datacenter."
        )
    return params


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
    params: VmConfParams,
    config: IbmcConfig,
    run_id: str,
    instances_name: Optional[str],
) -> List[NodeSpec]:
    """Return one :class:`NodeSpec` per ``nodeN`` entry, in numeric order.

    Nodes with a ``location`` are placed in that datacenter on a subnet picked
    round-robin from the platform's ``subnet_catalog`` (by node position);
    other nodes use the run datacenter and its default subnet.

    Raises:
        ValidationError: If the cluster conf has no nodes or a node entry is
            invalid (unknown location, no subnet, bad volume settings).
    """
    nodes = cluster_nodes(ceph_cluster)
    keys = node_keys(ceph_cluster)
    if not keys:
        raise ValidationError("The ceph-cluster section defines no nodes.")

    specs: List[NodeSpec] = []
    for position, node_key in enumerate(keys):
        node_dict = nodes.get(node_key)
        if not isinstance(node_dict, Mapping):
            raise ValidationError(f"{node_key} must be a mapping.")

        roles = RolesContainer(node_dict.get("role"))
        zone = config.zone
        subnet_name = config.default_subnet or params.subnet_name

        location = _per_cloud(node_dict.get("location"))
        if location:
            zone = config.resolve_datacenter(str(location))
            subnets = config.datacenter_subnets(zone)
            if not subnets:
                raise ValidationError(
                    f"No subnet found for datacenter '{zone}' while placing {node_key}."
                )
            subnet_name = subnets[position % len(subnets)]
            logger.info("%s: datacenter affinity to %s", node_key, zone)

        profile = config.profile or params.profile
        flavor = _per_cloud(node_dict.get("flavor"))
        if flavor and not config.profile_from_cli:
            profile = validate_name(flavor, f"{node_key} flavor")
            logger.info("%s: using flavor %s", node_key, profile)

        image_name = params.image_name
        node_image = _per_cloud(node_dict.get("image-name"))
        if node_image:
            image_name = validate_name(node_image, f"{node_key} image-name")

        count = _positive_int(
            node_dict.get("no-of-volumes") or 0, "no-of-volumes", MAX_VOLUMES, node_key
        )
        disk_size = 0
        if count:
            disk_size = _positive_int(
                node_dict.get("disk-size"), "disk-size", MAX_DISK_SIZE_GB, node_key
            )
            if not disk_size:
                raise ValidationError(
                    f"{node_key}: disk-size is required with volumes."
                )

        specs.append(
            NodeSpec(
                node_key=node_key,
                node_id=str(node_dict.get("id") or node_key),
                node_name=generate_node_name(
                    ceph_cluster.get("name") or "ceph",
                    instances_name,
                    run_id,
                    node_key,
                    roles,
                ),
                roles=roles,
                image_name=image_name,
                profile=profile,
                subnet_name=validate_name(subnet_name, f"{node_key} subnet"),
                zone=zone,
                key_name=config.platform.private_key or params.key_name,
                security_group=config.platform.security_group or params.security_group,
                no_of_volumes=count,
                disk_size=disk_size,
                cloud_data=str(node_dict.get("cloud-data") or params.cloud_data),
            )
        )
    return specs
