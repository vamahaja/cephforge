"""OcpVirtNode: one KubeVirt VirtualMachine.

The node creates a VM (with its root DataVolume template and a cloud-init
Secret), waits for it to be ready and to get an IP address through the
VirtualMachineInstance, and deletes it again. Only resources this tool created
are modified: an already existing VM or Secret of the same name is adopted
only when it carries this tool's labels.
"""

import ipaddress
from typing import Any, Dict, List, Optional

from cephforge.core.exceptions import NodeError
from cephforge.core.logger import get_logger
from cephforge.core.models import RolesContainer
from cephforge.providers.base import VMNode
from cephforge.providers.ocpvirt.api import (
    IP_POLL_TIMEOUT,
    POLL_INTERVAL,
    POLL_TIMEOUT,
    KubeApi,
    KubeApiError,
    Poller,
    is_log_attempt,
)
from cephforge.providers.ocpvirt.config import OcpVirtConfig
from cephforge.providers.ocpvirt.resources import (
    APP_LABEL,
    KUBEVIRT_GROUP,
    KUBEVIRT_VERSION,
    ResourceBuilder,
    cloudinit_secret_name,
    datavolume_names_from_vm,
    sanitize_k8s_name,
)
from cephforge.providers.ocpvirt.sizing import VmSizing, validate_node_params
from cephforge.providers.ocpvirt.volumes import DataVolumeManager

logger = get_logger("providers.ocpvirt.node")

VM_PLURAL = "virtualmachines"
VMI_PLURAL = "virtualmachineinstances"
_FAILED_PRINTABLE_STATUSES = ("ErrImagePull", "ImagePullBackOff")


class OcpVirtNode(VMNode):
    """A VirtualMachine on OCP Virtualization."""

    node_type = "ocpvirt"
    # IPv6 is not exposed for ocpvirt.
    ipv6_address: Optional[str] = None
    ipv6_subnet: Optional[str] = None

    def __init__(
        self,
        config: OcpVirtConfig,
        api: Optional[KubeApi] = None,
        *,
        node_id: str = "",
        roles: Any = None,
        poller: Optional[Poller] = None,
        vm_timeout: float = POLL_TIMEOUT,
        ip_timeout: float = IP_POLL_TIMEOUT,
    ) -> None:
        self.config = config
        self.namespace = config.namespace
        self.api = api or KubeApi.from_config(config)
        self.builder = ResourceBuilder(config)
        self.poller = poller or Poller(POLL_INTERVAL)
        self.datavolumes = DataVolumeManager(
            self.api, config, self.builder, self.poller
        )
        self.vm_timeout = vm_timeout
        self.ip_timeout = ip_timeout

        self.id = node_id
        self.role = (
            RolesContainer(roles) if not isinstance(roles, RolesContainer) else roles
        )
        self.node: Optional[Dict[str, Any]] = None
        self._subnet = ""
        self._cached_ip = ""
        self._volumes: List[str] = []
        self._precreated_volumes: List[str] = []
        # True once this tool created (or adopted a labelled) VM; only then
        # may the node be bound to the VM and deleted by cleanup.
        self._owns_vm = False

    @property
    def vmname(self) -> str:
        """The VM name in the namespace."""
        if not self.node:
            return ""
        return str((self.node.get("metadata") or {}).get("name", ""))

    @property
    def hostname(self) -> str:
        """The VM name (used as hostname)."""
        return self.vmname

    @property
    def shortname(self) -> str:
        """The hostname up to the first dot."""
        return self.hostname.split(".")[0] if self.hostname else ""

    @property
    def ip_address(self) -> str:
        """The primary IP address of the VMI (IPv4 preferred); '' if unknown."""
        if self._cached_ip:
            return self._cached_ip
        ip = self._get_vmi_ip() or ""
        if ip:
            self._cached_ip = ip
        return ip

    @property
    def subnet(self) -> str:
        """The subnet CIDR of the guest address ('' when unknown)."""
        if self._subnet:
            return self._subnet
        ip = self.ip_address
        if ip:
            self._subnet = self._derive_subnet(ip)
        return self._subnet

    @property
    def volumes(self) -> List[str]:
        """Names of the extra (non-root) data volumes of the VM."""
        if self._volumes:
            return self._volumes
        if not self.node:
            return []
        templates = (self.node.get("spec") or {}).get("dataVolumeTemplates") or []
        root_name = f"{self.hostname}-root"
        self._volumes = [
            name
            for name in ((t.get("metadata") or {}).get("name") for t in templates)
            if name and name != root_name
        ]
        return self._volumes

    @property
    def no_of_volumes(self) -> int:
        """The number of extra volumes attached to the VM."""
        return len(self.volumes)

    def attach(self, vm: Dict[str, Any]) -> None:
        """Wrap an existing VirtualMachine so its details can be read.

        Nothing is created or changed; the VM is not marked as created by this
        tool.
        """
        self.node = vm
        root_name = f"{self.vmname}-root"
        self._volumes = [
            name for name in datavolume_names_from_vm(vm) if name != root_name
        ]

    def _derive_subnet(self, ip: str) -> str:
        """Return the explicit subnet of the namespace config, else a /24."""
        if self.config.subnet:
            return self.config.subnet
        if ":" in ip:
            return ""
        try:
            return str(ipaddress.ip_network(f"{ip}/24", strict=False))
        except ValueError:
            return ""

    def _get(self, plural: str, name: str, strict: bool = False) -> Optional[dict]:
        """Return a namespaced KubeVirt object; None when missing.

        Errors other than 404 are logged and give None unless ``strict``.
        """
        try:
            return self.api.get_object(
                KUBEVIRT_GROUP,
                KUBEVIRT_VERSION,
                plural,
                name,
                namespace=self.namespace,
            )
        except KubeApiError as exc:
            if strict:
                raise
            logger.warning("Reading %s %s failed (%s)", plural, name, exc)
            return None

    def _get_vm(self, vm_name: str, strict: bool = False) -> Optional[dict]:
        return self._get(VM_PLURAL, vm_name, strict)

    def _get_vmi(self, vm_name: str) -> Optional[dict]:
        return self._get(VMI_PLURAL, vm_name)

    def _vmi_addresses(self) -> Dict[str, List[str]]:
        """Return the IPv4/IPv6 addresses reported by the VMI."""
        found: Dict[str, List[str]] = {"v4": [], "v6": []}
        if not self.vmname:
            return found
        vmi = self._get_vmi(self.vmname)
        for iface in ((vmi or {}).get("status") or {}).get("interfaces") or []:
            candidates = []
            if iface.get("ipAddress"):
                candidates.append(iface["ipAddress"])
            candidates.extend(iface.get("ipAddresses") or [])
            for ip in candidates:
                if ip:
                    found["v6" if ":" in ip else "v4"].append(ip)
        return found

    def _get_vmi_ip(self) -> Optional[str]:
        """Return the VMI IP address, preferring IPv4."""
        found = self._vmi_addresses()
        if found["v4"]:
            return found["v4"][0]
        if found["v6"]:
            return found["v6"][0]
        return None

    def get_private_ip(self) -> str:
        """Alias of :attr:`ip_address`."""
        return self.ip_address

    def _wait_until_vm_ready(
        self, vm_name: str, timeout: Optional[float] = None
    ) -> None:
        """Wait until the VM is Ready/Running.

        Raises:
            NodeError: On an image pull failure or when the timeout expires.
        """
        timeout = self.vm_timeout if timeout is None else timeout
        last = {"status": "unknown"}

        def check(attempt: int) -> bool:
            vm = self._get_vm(vm_name)
            if not vm:
                if is_log_attempt(attempt):
                    logger.info("Waiting for VirtualMachine %s: not found yet", vm_name)
                return False
            status = vm.get("status") or {}
            printable = status.get("printableStatus", "")
            last["status"] = printable or "unknown"
            ready = any(
                cond.get("type") == "Ready" and cond.get("status") == "True"
                for cond in status.get("conditions") or []
            )
            if ready or printable == "Running":
                logger.info("VirtualMachine %s is ready (%s)", vm_name, printable)
                return True
            if printable in _FAILED_PRINTABLE_STATUSES:
                raise NodeError(f"VirtualMachine {vm_name} failed: {printable}")
            if is_log_attempt(attempt):
                logger.info(
                    "Waiting for VirtualMachine %s: status=%s", vm_name, last["status"]
                )
            return False

        if not self.poller.wait(check, timeout):
            raise NodeError(
                f"VirtualMachine {vm_name} not ready within {int(timeout)}s "
                f"(last status: {last['status']})"
            )

    def _wait_until_ip_known(
        self, vm_name: str, timeout: Optional[float] = None
    ) -> None:
        """Poll the VMI until an IPv4 address is assigned.

        When only an IPv6 address shows up before the timeout it is accepted.

        Raises:
            NodeError: If no IP address is known when the timeout expires.
        """
        timeout = self.ip_timeout if timeout is None else timeout

        def check(attempt: int) -> bool:
            self.node = self._get_vm(vm_name) or self.node
            found = self._vmi_addresses()
            if found["v4"]:
                logger.info("VirtualMachine %s has IP %s", vm_name, found["v4"][0])
                return True
            if found["v6"]:
                logger.debug(
                    "VirtualMachine %s has an IPv6 address; waiting for IPv4", vm_name
                )
            return False

        if self.poller.wait(check, timeout):
            return
        self.node = self._get_vm(vm_name) or self.node
        ip = self._get_vmi_ip()
        if ip:
            logger.warning(
                "VirtualMachine %s timed out waiting for IPv4; using %s", vm_name, ip
            )
            return
        raise NodeError(f"VirtualMachine {vm_name} has no IP within {int(timeout)}s")

    def _wait_until_vm_deleted(
        self, vm_name: str, timeout: Optional[float] = None
    ) -> None:
        timeout = self.vm_timeout if timeout is None else timeout

        def check(_attempt: int) -> bool:
            try:
                return self._get_vm(vm_name, strict=True) is None
            except KubeApiError:
                return False

        if not self.poller.wait(check, timeout):
            raise NodeError(f"VirtualMachine {vm_name} still present after delete")

    def _wait_until_vmi_phase(
        self,
        vm_name: str,
        phase: str,
        timeout: Optional[float] = None,
        allow_missing: bool = False,
    ) -> None:
        timeout = self.vm_timeout if timeout is None else timeout

        def check(_attempt: int) -> bool:
            vmi = self._get_vmi(vm_name)
            if vmi is None:
                return allow_missing
            return (vmi.get("status") or {}).get("phase") == phase

        if not self.poller.wait(check, timeout):
            raise NodeError(
                f"VMI {vm_name} did not reach phase {phase} within {int(timeout)}s"
            )

    def _ensure_cloudinit_secret(self, secret_name: str, cloud_data: str) -> None:
        """Create the cloud-init Secret (replace one this tool created).

        Raises:
            NodeError: If the Secret cannot be created or a foreign Secret of
                the same name exists.
        """
        body = self.builder.cloudinit_secret(secret_name, cloud_data)
        try:
            try:
                self.api.create_secret(self.namespace, body)
                logger.info("Created cloud-init Secret %s", secret_name)
                return
            except KubeApiError as exc:
                if exc.status != 409:
                    raise
            existing = self.api.read_secret(secret_name, self.namespace)
            labels = (
                getattr(getattr(existing, "metadata", None), "labels", None)
            ) or {}
            if existing is not None and labels.get(f"{APP_LABEL}/cloudinit") != "true":
                raise NodeError(
                    f"Secret {secret_name} already exists and was not created "
                    "by this tool; refusing to replace it."
                )
            self.api.replace_secret(secret_name, self.namespace, body)
            logger.info("Replaced cloud-init Secret %s", secret_name)
        except KubeApiError as exc:
            raise NodeError(
                f"Failed to create cloud-init Secret {secret_name}."
            ) from exc

    def _delete_cloudinit_secret(self, secret_name: str) -> None:
        """Best-effort delete of a cloud-init Secret created by this tool."""
        try:
            existing = self.api.read_secret(secret_name, self.namespace)
            if existing is None:
                return
            labels = (
                getattr(getattr(existing, "metadata", None), "labels", None)
            ) or {}
            if labels.get(f"{APP_LABEL}/cloudinit") != "true":
                logger.warning(
                    "Secret %s was not created by this tool; not deleting it",
                    secret_name,
                )
                return
            self.api.delete_secret(secret_name, self.namespace)
            logger.info("Deleted cloud-init Secret %s", secret_name)
        except KubeApiError as exc:
            if exc.status != 404:
                logger.warning(
                    "Deleting cloud-init Secret %s failed (%s)", secret_name, exc
                )

    def create(
        self,
        node_name: str,
        image_name: str,
        cloud_data: str,
        precreated_volume_names: List[str],
        sizing: VmSizing,
    ) -> None:
        """Create the VirtualMachine and wait until it is ready with an IP.

        Args:
            node_name: Desired VM name (sanitised for Kubernetes).
            image_name: Resolved image name (``datasource://ns/name``, https
                URL or registry reference).
            cloud_data: cloud-init user data (stored in a Secret, never logged).
            precreated_volume_names: Existing blank DataVolumes to attach.
            sizing: Instance type or cpu + memory, and the secure boot flag.

        Raises:
            NodeError: When the VM cannot be created or does not become ready.
                The VM is left in place for the caller to delete.
        """
        validate_node_params(
            {
                "node-name": node_name,
                "image-name": image_name,
                "precreated_volume_names": precreated_volume_names,
            }
        )
        self._precreated_volumes = list(precreated_volume_names)

        vm_name = sanitize_k8s_name(node_name)
        secret_name = cloudinit_secret_name(vm_name)
        # Raises ValidationError for a bad sizing/image before anything is created.
        vm_body = self.builder.virtual_machine(
            node_name,
            image_name,
            self._precreated_volumes,
            cloudinit_secret=secret_name,
            instancetype=sizing.instancetype,
            cpu=sizing.cpu,
            memory=sizing.memory,
            secure_boot=sizing.secure_boot,
        )
        self._ensure_cloudinit_secret(secret_name, cloud_data)
        logger.info(
            "Creating VirtualMachine %s in namespace %s", vm_name, self.namespace
        )

        try:
            self._create_vm_object(vm_name, vm_body)
            self.node = self._get_vm(vm_name)
            self._wait_until_vm_ready(vm_name)
            self._wait_until_ip_known(vm_name)
            self.node = self._get_vm(vm_name)
            if not self.node:
                raise NodeError(
                    f"Failed to fetch VirtualMachine {vm_name} after create"
                )
            ip = self.ip_address
            if ip:
                self._cached_ip = ip
                self._subnet = self._derive_subnet(ip)
            if self._precreated_volumes:
                self._volumes = list(self._precreated_volumes)
            logger.info(
                "Created VirtualMachine %s with IP %s%s",
                vm_name,
                ip,
                f" subnet {self._subnet}" if self._subnet else "",
            )
        except NodeError:
            self._after_failed_create(vm_name, secret_name)
            raise
        except Exception as exc:
            logger.debug("Creating VirtualMachine %s failed", vm_name, exc_info=True)
            self._after_failed_create(vm_name, secret_name)
            raise NodeError(f"Failed to create VM {vm_name}.") from exc

    def _create_vm_object(self, vm_name: str, body: Dict[str, Any]) -> None:
        """Create the VM; adopt an existing VM only when this tool created it."""
        try:
            self.api.create_object(
                KUBEVIRT_GROUP, KUBEVIRT_VERSION, VM_PLURAL, self.namespace, body
            )
            self._owns_vm = True
            return
        except KubeApiError as exc:
            if exc.status != 409:
                raise NodeError(f"Failed to create VM {vm_name}.") from exc
        existing = self._get_vm(vm_name)
        labels = ((existing or {}).get("metadata") or {}).get("labels") or {}
        if labels.get(f"{APP_LABEL}/node-name") != vm_name:
            raise NodeError(
                f"VirtualMachine {vm_name} already exists and was not created "
                "by this tool; refusing to use it."
            )
        self._owns_vm = True
        logger.warning("VirtualMachine %s already exists; waiting for it", vm_name)

    def _after_failed_create(self, vm_name: str, secret_name: str) -> None:
        """Keep a VM that exists; drop the Secret when the VM never appeared."""
        if self._get_vm(vm_name) is None:
            self._delete_cloudinit_secret(secret_name)
            return
        if self._owns_vm:
            self.node = self.node or self._get_vm(vm_name)
            logger.warning(
                "Leaving VirtualMachine %s and its cloud-init Secret in place "
                "after a create failure",
                vm_name,
            )

    def delete(self) -> None:
        """Delete the VM, its pre-created DataVolumes and the cloud-init Secret.

        Raises:
            NodeError: If the VM cannot be deleted or stays present.
        """
        if not self.node:
            return
        vm_name = self.vmname
        if not vm_name:
            self.node = None
            return

        volume_names = list(
            dict.fromkeys(
                self._precreated_volumes + datavolume_names_from_vm(self.node)
            )
        )
        logger.info("Deleting VirtualMachine %s in %s", vm_name, self.namespace)
        try:
            self.api.delete_object(
                KUBEVIRT_GROUP, KUBEVIRT_VERSION, VM_PLURAL, self.namespace, vm_name
            )
        except KubeApiError as exc:
            if exc.status == 404:
                logger.info("VirtualMachine %s already deleted", vm_name)
            else:
                raise NodeError(f"Failed to delete {vm_name}.") from exc

        self._wait_until_vm_deleted(vm_name)
        self.datavolumes.cleanup(volume_names)
        self._precreated_volumes = []
        self._delete_cloudinit_secret(self._secret_name_of_vm(vm_name))
        self.node = None
        logger.info("Removed VirtualMachine %s", vm_name)

    def _secret_name_of_vm(self, vm_name: str) -> str:
        """Return the cloud-init Secret referenced by the VM (or the default)."""
        spec = ((self.node or {}).get("spec") or {}).get("template", {}).get(
            "spec"
        ) or {}
        for volume in spec.get("volumes") or []:
            ref = (volume.get("cloudInitNoCloud") or {}).get("secretRef") or {}
            if ref.get("name"):
                return str(ref["name"])
        return cloudinit_secret_name(vm_name)

    def shutdown(self, wait: bool = False) -> None:
        """Stop the VM (``spec.running=False``)."""
        if not self.node:
            return
        vm_name = self.hostname
        logger.info("Shutting down VirtualMachine %s", vm_name)
        self._patch_running(vm_name, False)
        if wait:
            self._wait_until_vmi_phase(vm_name, "Succeeded", allow_missing=True)

    def power_on(self) -> None:
        """Start the VM (``spec.running=True``) and wait until it is ready."""
        if not self.node:
            return
        vm_name = self.hostname
        logger.info("Powering on VirtualMachine %s", vm_name)
        self._patch_running(vm_name, True)
        self._wait_until_vm_ready(vm_name)
        self.node = self._get_vm(vm_name)

    def _patch_running(self, vm_name: str, running: bool) -> None:
        try:
            self.api.patch_object(
                KUBEVIRT_GROUP,
                KUBEVIRT_VERSION,
                VM_PLURAL,
                self.namespace,
                vm_name,
                {"spec": {"running": running}},
            )
        except KubeApiError as exc:
            raise NodeError(f"Failed to change the power state of {vm_name}.") from exc
