"""``IbmcNode``: one IBM Cloud VPC instance.

The node creates the instance (boot volume, data volumes, primary interface in
the chosen subnet/zone, SSH keys, cloud-init user data), waits until it
runs, registers the DNS records and exposes the properties the provisioner
needs. ``delete`` removes the DNS records and the instance (the volumes are
attached with ``delete_volume_on_instance_delete``).

Ownership: a node only deletes an instance it created itself
(``_owns_instance``), or one that was handed in explicitly via ``attach``.
:meth:`create` refuses to start when an instance of the same name exists, so a
pre-existing instance is never adopted or touched.

The user data (cloud-init) may contain SSH public keys; it is passed to the
API but never logged, and never shown in ``repr`` or error messages.
"""

import ipaddress
import socket
from typing import Any, Callable, Dict, List, Optional

from cephforge.core.exceptions import NodeError, ValidationError
from cephforge.core.logger import get_logger
from cephforge.core.models import RolesContainer
from cephforge.providers.base import VMNode
from cephforge.providers.ibmc.api import IbmcApi, IbmcApiError, Waiter
from cephforge.providers.ibmc.config import IbmcConfig
from cephforge.providers.ibmc.dns import DnsRecords
from cephforge.providers.ibmc.lookup import ResourceResolver

logger = get_logger("providers.ibmc.node")

VM_TIMEOUT = 1200
DELETE_TIMEOUT = 600
DEFAULT_SUBNET_PREFIX = 24


class IbmcNode(VMNode):
    """A VPC instance, the VM object of the ibmc provider."""

    node_type = "ibmc"

    ipv6_address: Optional[str] = None
    ipv6_subnet: Optional[str] = None

    def __init__(
        self,
        config: IbmcConfig,
        api: IbmcApi,
        *,
        resolver: Optional[ResourceResolver] = None,
        dns: Optional[DnsRecords] = None,
        waiter: Optional[Waiter] = None,
        node_id: str = "",
        roles: Any = None,
        resolve_hostname: Optional[Callable[[str], Optional[str]]] = None,
        vm_timeout: float = VM_TIMEOUT,
        delete_timeout: float = DELETE_TIMEOUT,
    ) -> None:
        """Create the (not yet created) node object.

        Args:
            config: Resolved credentials and platform.
            api: IBM Cloud API wrapper.
            resolver: Name resolver shared between the nodes of a run.
            dns: DNS record manager shared between the nodes of a run.
            waiter: Wait helper (tests inject a fake clock).
            node_id: Node id of the cluster conf (``node1``).
            roles: Roles of the node.
            resolve_hostname: ``ip -> hostname`` reverse lookup (tests).
            vm_timeout: Seconds to wait for the instance state changes.
            delete_timeout: Seconds to wait for the instance removal.
        """
        self.config = config
        self.api = api
        self.resolver = resolver or ResourceResolver(api, config.vpc_name)
        self.dns = dns or DnsRecords(api, config.dns_zone_name, config.dns_svc_id)
        self.waiter = waiter or Waiter()
        self._resolve_hostname = resolve_hostname or _reverse_lookup
        self.vm_timeout = vm_timeout
        self.delete_timeout = delete_timeout

        self.id = node_id
        self.role = (
            RolesContainer(roles) if not isinstance(roles, RolesContainer) else roles
        )
        self.node: Optional[Dict[str, Any]] = None
        self._subnet = ""
        self._owns_instance = False
        self._dns_touched = False

    def __repr__(self) -> str:
        name = (self.node or {}).get("name", "")
        return f"IbmcNode(id={self.id!r}, name={name!r})"

    @property
    def vmname(self) -> str:
        """Name of the instance ('' before it was created)."""
        return str((self.node or {}).get("name", ""))

    @property
    def ip_address(self) -> str:
        """Private IPv4 address of the primary network interface."""
        if not self.node:
            raise NodeError("The instance has not been created.")
        try:
            return str(self.node["primary_network_interface"]["primary_ip"]["address"])
        except (KeyError, TypeError) as exc:
            raise NodeError(f"{self.vmname} has no primary IP address.") from exc

    @property
    def floating_ips(self) -> List[str]:
        """Addresses of the available floating IPs of the primary interface."""
        if not self.node:
            return []
        interface = self.node["primary_network_interface"]["id"]
        items = self.api.list_floating_ips(self.node["id"], interface)
        return [str(x["address"]) for x in items if x.get("status") == "available"]

    @property
    def public_ip_address(self) -> str:
        """First floating IP of the node.

        Raises:
            NodeError: If the node has no floating IP.
        """
        addresses = self.floating_ips
        if not addresses:
            raise NodeError(f"{self.vmname} has no floating IP.")
        return addresses[0]

    @property
    def hostname(self) -> str:
        """Reverse-DNS name of the private IP, else the instance name."""
        if not self.node:
            return ""
        try:
            name = self._resolve_hostname(self.ip_address)
        except NodeError:
            name = None
        return name or self.vmname

    @property
    def shortname(self) -> str:
        """Hostname up to the first dot."""
        return self.hostname.split(".")[0]

    @property
    def volumes(self) -> List[Dict[str, Any]]:
        """Data volume attachments (the boot volume is excluded)."""
        if not self.node:
            return []
        name = self.vmname
        data_volumes = []
        for attachment in self.node.get("volume_attachments") or []:
            volume_name = str((attachment.get("volume") or {}).get("name", ""))
            if attachment.get("type") == "boot" or volume_name == f"{name}-boot":
                continue
            if name and name in volume_name:
                data_volumes.append(attachment)
        return data_volumes

    @property
    def no_of_volumes(self) -> int:
        """Number of data volumes attached to the instance."""
        return len(self.volumes)

    @property
    def subnet(self) -> str:
        """IPv4 CIDR of the subnet of the primary interface."""
        if self._subnet:
            return self._subnet
        if not self.node:
            return ""
        subnet_id = self.node["primary_network_interface"]["subnet"]["id"]
        cidr = self.api.get_subnet(subnet_id).get("ipv4_cidr_block")
        if cidr:
            self._subnet = str(cidr)
        else:
            self._subnet = _derive_subnet(self.ip_address)
        return self._subnet

    def attach(self, instance: Dict[str, Any]) -> None:
        """Wrap an instance the caller created (``delete`` will remove it)."""
        self.node = instance
        self._owns_instance = True

    def create(
        self,
        node_name: str,
        image_name: str,
        profile: str,
        subnet_name: str,
        zone: str,
        key_name: str,
        security_group: str,
        user_data: str = "",
        no_of_volumes: int = 0,
        disk_size: Any = 0,
    ) -> None:
        """Create the instance and register its DNS records.

        Args:
            node_name: Instance name (lower-cased for the API).
            image_name: Name of the image.
            profile: Instance profile, e.g. ``bx2-2x8``.
            subnet_name: Subnet of the primary interface (must be in ``zone``).
            zone: Datacenter the instance is placed in.
            key_name: Name of the SSH key registered in IBM Cloud.
            security_group: Security group of the primary interface.
            user_data: Cloud-init user data (never logged).
            no_of_volumes: Number of data volumes.
            disk_size: Capacity of each data volume in GB.

        Raises:
            ValidationError: If an instance with the name exists or a named
                resource does not exist (never retried).
            NodeError: If the request fails or the instance does not run.
        """
        name = node_name.lower()
        logger.info("Creating instance %s in zone %s", name, zone)
        try:
            self._create(
                name,
                image_name,
                profile,
                subnet_name,
                zone,
                key_name,
                security_group,
                user_data,
                no_of_volumes,
                disk_size,
            )
        except (NodeError, ValidationError):
            raise
        except IbmcApiError as exc:
            logger.debug("Create failure detail of %s", name, exc_info=True)
            raise NodeError(f"Failed to create instance {name}.") from exc
        except Exception as exc:
            logger.debug("Create failure detail of %s", name, exc_info=True)
            raise NodeError(
                f"Unknown error. Failed to create instance {name}."
            ) from exc

    def _create(
        self,
        name: str,
        image_name: str,
        profile: str,
        subnet_name: str,
        zone: str,
        key_name: str,
        security_group: str,
        user_data: str,
        no_of_volumes: int,
        disk_size: Any,
    ) -> None:
        if self.api.find_instance(name) is not None:
            raise ValidationError(
                f"An instance named {name} already exists; use a unique --env."
            )

        subnet = self.resolver.subnet(subnet_name)
        subnet_zone = (subnet.get("zone") or {}).get("name")
        if subnet_zone and subnet_zone != zone:
            raise NodeError(
                f"Subnet {subnet_name} belongs to zone {subnet_zone} but "
                f"{name} is placed in {zone}."
            )
        self._subnet = str(subnet.get("ipv4_cidr_block") or "")

        prototype = self.build_prototype(
            name,
            image_id=self.resolver.image_id(image_name),
            profile=profile,
            subnet_id=str(subnet["id"]),
            security_group_id=self.resolver.security_group_id(security_group),
            key_id=self.resolver.key_id(key_name),
            zone=zone,
            user_data=user_data,
            no_of_volumes=no_of_volumes,
            disk_size=disk_size,
        )

        instance = self.api.create_instance(prototype)
        self.node = instance
        self._owns_instance = True
        self._wait_until_state(str(instance["id"]), "running")
        self.node = self.api.get_instance(str(instance["id"]))
        if self.node is None:
            raise NodeError(f"Instance {name} disappeared after its creation.")

        self._dns_touched = True
        self.dns.add_node_records(self.vmname, self.ip_address)

    def build_prototype(
        self,
        name: str,
        *,
        image_id: str,
        profile: str,
        subnet_id: str,
        security_group_id: str,
        key_id: str,
        zone: str,
        user_data: str = "",
        no_of_volumes: int = 0,
        disk_size: Any = 0,
    ) -> Dict[str, Any]:
        """Return the instance prototype of the create request."""
        volume_profile = {"name": self.config.volume_profile}
        keys: List[Dict[str, str]] = [{"id": key_id}]
        keys.extend({"fingerprint": fp} for fp in self.config.ssh_key_fingerprints)
        attachments = [
            {
                "delete_volume_on_instance_delete": True,
                "volume": {
                    "name": f"{name}-{index}",
                    "profile": volume_profile,
                    "capacity": disk_size,
                },
            }
            for index in range(no_of_volumes)
        ]
        return {
            "name": name,
            "keys": keys,
            "profile": {"name": profile},
            "resource_group": {"id": self.config.resource_group_id},
            "user_data": user_data,
            "boot_volume_attachment": {
                "volume": {"name": f"{name}-boot", "profile": volume_profile}
            },
            "volume_attachments": attachments,
            "vpc": {"id": self.resolver.vpc_id()},
            "image": {"id": image_id},
            "primary_network_interface": {
                "allow_ip_spoofing": False,
                "subnet": {"id": subnet_id},
                "security_groups": [{"id": security_group_id}],
            },
            "zone": {"name": zone},
        }

    def _wait_until_state(self, instance_id: str, target: str) -> None:
        """Wait until the instance reaches ``target``.

        Raises:
            NodeError: If it fails, vanishes or the timeout expires.
        """
        last: Dict[str, Any] = {}

        def check(_attempt: int) -> bool:
            instance = self.api.get_instance(instance_id)
            if instance is None:
                raise NodeError("The instance disappeared while waiting for it.")
            last.update(instance)
            if instance.get("status") == "failed":
                raise NodeError(f"Instance {instance.get('name', '')} failed.")
            return instance.get("status") == target

        if not self.waiter.wait(check, self.vm_timeout):
            raise NodeError(
                f"{last.get('name', 'The instance')} is in state "
                f"{last.get('status', 'unknown')}, expected {target}."
            )
        logger.info("%s is %s", last.get("name", instance_id), target)

    def delete(self) -> None:
        """Remove the DNS records and the instance (and its volumes).

        Nothing happens for a node whose instance was not created by this tool.

        Raises:
            NodeError: If the instance does not disappear in time.
        """
        if not self.node or not self._owns_instance:
            return
        node_id = str(self.node["id"])
        name = self.vmname

        if self._dns_touched:
            try:
                self.dns.remove_node_records(name)
            except Exception:
                logger.warning("Could not remove the DNS records of %s", name)
                logger.debug("DNS removal detail", exc_info=True)
            self._dns_touched = False

        logger.info("Removing instance %s", name)
        try:
            existed = self.api.delete_instance(node_id)
        except IbmcApiError as exc:
            raise NodeError(f"Failed to remove {name}.") from exc
        if existed:

            def gone(_attempt: int) -> bool:
                try:
                    return self.api.get_instance(node_id) is None
                except IbmcApiError:
                    return False

            if not self.waiter.wait(gone, self.delete_timeout):
                raise NodeError(f"Failed to remove {name}.")
        self.node = None
        self._owns_instance = False
        logger.info("Removed instance %s", name)

    def cleanup(self) -> None:
        """Remove what a failed :meth:`create` left behind.

        Only an instance created and owned by this node is removed.
        """
        self.delete()

    def shutdown(self, wait: bool = False) -> None:
        """Stop the instance, optionally waiting until it is stopped."""
        if not self.node:
            return
        logger.info("Shutting down %s", self.vmname)
        try:
            self.api.instance_action(str(self.node["id"]), "stop")
        except IbmcApiError as exc:
            raise NodeError(f"Failed to stop {self.vmname}.") from exc
        if wait:
            self._wait_until_state(str(self.node["id"]), "stopped")

    def power_on(self) -> None:
        """Start the instance and wait until it runs."""
        if not self.node:
            return
        logger.info("Powering on %s", self.vmname)
        try:
            self.api.instance_action(str(self.node["id"]), "start")
        except IbmcApiError as exc:
            raise NodeError(f"Failed to start {self.vmname}.") from exc
        self._wait_until_state(str(self.node["id"]), "running")
        self.node = self.api.get_instance(str(self.node["id"])) or self.node


def _derive_subnet(ip: str) -> str:
    """Return the /24 network of ``ip`` (fallback when the CIDR is unknown)."""
    network = ipaddress.ip_network(f"{ip}/{DEFAULT_SUBNET_PREFIX}", strict=False)
    return str(network)


def _reverse_lookup(ip: str) -> Optional[str]:
    """Return the reverse-DNS name of ``ip`` or None."""
    try:
        return socket.gethostbyaddr(ip)[0]
    except (OSError, UnicodeError):
        return None
