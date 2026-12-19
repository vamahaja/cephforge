"""``OnecloudNode``: one OneCloud VM.

The node wraps the VM mapping of ``GET /vm`` and exposes the properties the
provisioner needs (``ip_address``, ``hostname``, ``subnet``, ``no_of_volumes``
...). ``delete`` removes the VM through the API.

The extra data disks of a VM are the entries of ``resources.disk`` after the
OS disk that are larger than zero (new images report ``[100, 0, 0]``).
"""

import ipaddress
from typing import Any, Dict, List, Optional

from cephforge.core.exceptions import NodeError
from cephforge.core.logger import get_logger
from cephforge.core.models import RolesContainer
from cephforge.providers.base import VMNode
from cephforge.providers.onecloud.api import OnecloudApi, vm_id, vm_ip, vm_name

logger = get_logger("providers.onecloud.node")

DEFAULT_PREFIX = 24


def extra_disk_sizes(vm: Dict[str, Any]) -> Optional[List[int]]:
    """Return the sizes (GB) of the extra data disks of a VM.

    Index 0 of ``resources.disk`` is the OS disk and zero slots are not disks.
    Returns None when the VM has no ``resources.disk`` information.
    """
    resources = vm.get("resources")
    if not isinstance(resources, dict) or "disk" not in resources:
        return None
    disks = resources.get("disk")
    if not isinstance(disks, list):
        return []
    sizes = []
    for size in disks[1:]:
        try:
            value = int(size)
        except (TypeError, ValueError):
            continue
        if value > 0:
            sizes.append(value)
    return sizes


class OnecloudNode(VMNode):
    """A OneCloud VM, the VM object of the onecloud provider."""

    node_type = "onecloud"

    ipv6_address: Optional[str] = None
    ipv6_subnet: Optional[str] = None

    def __init__(
        self,
        vm: Dict[str, Any],
        api: OnecloudApi,
        *,
        node_id: str = "",
        roles: Any = None,
    ) -> None:
        """Wrap a VM of the API.

        Args:
            vm: VM mapping of ``GET /vm`` / ``GET /vm/{id}``.
            api: OneCloud API client (used by :meth:`delete`).
            node_id: Node id of the topology (``node1``).
            roles: Roles of the node.
        """
        self.node = vm
        self.api = api
        self.id = node_id
        self.role = (
            RolesContainer(roles) if not isinstance(roles, RolesContainer) else roles
        )

    def __repr__(self) -> str:
        return f"OnecloudNode(id={self.id!r}, name={self.vmname!r})"

    @property
    def vmid(self) -> Optional[int]:
        """OneCloud VM id."""
        return vm_id(self.node)

    @property
    def vmname(self) -> str:
        """Name of the VM in OneCloud."""
        return vm_name(self.node)

    @property
    def ip_address(self) -> str:
        """IPv4 address of the VM ('' when it has none)."""
        return vm_ip(self.node)

    @property
    def hostname(self) -> str:
        """Hostname reported by OneCloud, else the VM name."""
        network = self.node.get("network")
        network = network if isinstance(network, dict) else {}
        fqdn = str(network.get("fqdn") or "")
        return str(network.get("hostname") or fqdn.split(".")[0] or self.vmname)

    @property
    def shortname(self) -> str:
        """Hostname up to the first dot."""
        return self.hostname.split(".")[0]

    @property
    def subnet(self) -> str:
        """IPv4 network CIDR of the VM ('' without an address).

        The netmask of the network is used; /24 when it is not reported.
        """
        address = self.ip_address
        if not address:
            return ""
        network = self.node.get("network")
        network = network if isinstance(network, dict) else {}
        mask = network.get("netmask") or network.get("subnet_mask") or DEFAULT_PREFIX
        try:
            return str(ipaddress.IPv4Interface(f"{address}/{mask}").network)
        except ValueError:
            return ""

    @property
    def volumes(self) -> List[int]:
        """Sizes (GB) of the extra data disks.

        The API does not report device names, so only the sizes are known.
        """
        return extra_disk_sizes(self.node) or []

    @property
    def no_of_volumes(self) -> int:
        """Number of extra data disks (the OS disk is not counted)."""
        return len(self.volumes)

    def delete(self) -> None:
        """Delete the VM; a VM that is already gone is not an error.

        Raises:
            NodeError: If the VM has no id.
            OnecloudApiError: If the API refuses the request.
        """
        vmid = self.vmid
        if vmid is None:
            raise NodeError("Cannot delete the VM: it has no id.")
        if self.api.delete_vm(vmid):
            logger.info("Deleted VM %s (%s)", vmid, self.vmname)
        else:
            logger.info("VM %s (%s) does not exist any more", vmid, self.vmname)
