"""VM configuration and node validation and VM sizing (profile or cpu+memory)."""

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional

from cephforge.core.exceptions import NodeError, ProviderError, ValidationError
from cephforge.core.logger import get_logger
from cephforge.providers.common import cluster_nodes
from cephforge.providers.ocpvirt.api import KubeApi
from cephforge.providers.ocpvirt.config import (
    OcpVirtConfig,
    OcpVirtCustomConfig,
)
from cephforge.providers.ocpvirt.quota import QuotaChecker
from cephforge.providers.ocpvirt.resources import (
    INSTANCETYPE_GROUP,
    INSTANCETYPE_PLURAL,
    INSTANCETYPE_VERSION,
    domain_resources,
)

logger = get_logger("providers.ocpvirt.sizing")


@dataclass(frozen=True)
class VmConfParams:
    """Shared create parameters derived from the VM configuration / cluster conf."""

    image_name: str
    cloud_data: str = ""


def validate_vm_conf(
    vm_conf: Optional[Mapping[str, Any]],
    ceph_cluster: Mapping[str, Any],
    config: OcpVirtConfig,
) -> VmConfParams:
    """Validate the VM configuration and resolve the image name.

    The cluster-level ``image-name`` wins over ``instance.create.image-name``;
    ``instance.setup`` is the cloud-init user data.

    Raises:
        ValidationError: If the VM configuration or the image name is missing/invalid.
    """
    if not vm_conf:
        raise ValidationError(
            "A VM configuration is required for OCP Virt provisioning."
        )
    instance = vm_conf.get("instance") or {}
    create = instance.get("create") or {}
    image_name = ceph_cluster.get("image-name") or create.get("image-name")
    if isinstance(image_name, Mapping):
        image_name = image_name.get("ocpvirt")
    if not image_name:
        raise ValidationError(
            "OCP Virt create: image-name is required in the VM configuration or the "
            "cluster conf."
        )
    return VmConfParams(
        image_name=config.resolve_image(image_name),
        cloud_data=str(instance.get("setup") or ""),
    )


def validate_node_params(params: Mapping[str, Any]) -> None:
    """Validate the per-node parameters before the VM is created.

    Raises:
        NodeError: If a required key is missing or the volume list is invalid.
    """
    volumes = params.get("precreated_volume_names")
    if volumes is None:
        raise NodeError(
            "precreated_volume_names is required for OCP Virt VM create "
            "(use [] when no extra volumes are needed)."
        )
    if not isinstance(volumes, list):
        raise NodeError("precreated_volume_names must be a list.")
    for key in ("node-name", "image-name"):
        if not params.get(key):
            raise NodeError(f"{key} is required for OCP Virt node setup.")


@dataclass(frozen=True)
class VmSizing:
    """Compute sizing of every VM: an instance type or cpu + memory."""

    secure_boot: bool = True
    instancetype: str = ""
    cpu: Optional[int] = None
    memory: Optional[str] = None


def list_instancetypes(api: KubeApi) -> List[str]:
    """Return the sorted names of the cluster instance types."""
    items = api.list_objects(
        INSTANCETYPE_GROUP, INSTANCETYPE_VERSION, INSTANCETYPE_PLURAL
    )
    return sorted(
        name for item in items if (name := (item.get("metadata") or {}).get("name"))
    )


def resolve_instancetype(api: KubeApi, profile_name: str) -> str:
    """Check ``ocpvirt_profile`` against the cluster instance types.

    Raises:
        ValidationError: If the profile does not exist on the cluster.
        ProviderError: If the instance types cannot be listed.
    """
    try:
        available = list_instancetypes(api)
    except ProviderError as exc:
        raise ProviderError("Failed to list the cluster instance types.") from exc
    if profile_name not in available:
        raise ValidationError(
            f"Unknown ocpvirt_profile {profile_name!r}; available instance "
            f"types: {', '.join(available) or '(none)'}."
        )
    return profile_name


def apply_vm_profile(
    custom: OcpVirtCustomConfig,
    config: OcpVirtConfig,
    api: KubeApi,
    quota: QuotaChecker,
) -> VmSizing:
    """Resolve the VM sizing from the custom config.

    Explicit cpu + memory take precedence and are validated against the
    namespace LimitRange max; otherwise the profile (default ``o1.large``) is
    checked against the cluster instance types.
    """
    if custom.custom_sizing:
        assert custom.cpu is not None  # noqa: S101
        quota.validate_limitrange(int(custom.cpu), str(custom.memory))
        logger.info(
            "Using OCP Virt custom resources: guest cpu=%s memory=%s, "
            "pod requests/limits=%s, secure_boot=%s",
            custom.cpu,
            custom.memory,
            domain_resources(int(custom.cpu), str(custom.memory))["requests"],
            custom.secure_boot,
        )
        return VmSizing(
            secure_boot=custom.secure_boot, cpu=custom.cpu, memory=custom.memory
        )

    instancetype = resolve_instancetype(api, str(custom.profile))
    logger.info(
        "Using OCP Virt cluster instance type %s, secure_boot=%s",
        instancetype,
        custom.secure_boot,
    )
    return VmSizing(secure_boot=custom.secure_boot, instancetype=instancetype)


def node_entries(ceph_cluster: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Return the ``nodeN`` mappings (``node1``..``nodeN``, consecutive)."""
    node_map = cluster_nodes(ceph_cluster)
    nodes: List[Dict[str, Any]] = []
    for idx in range(1, 100):
        node = node_map.get(f"node{idx}")
        if not node:
            break
        nodes.append(node)
    return nodes
