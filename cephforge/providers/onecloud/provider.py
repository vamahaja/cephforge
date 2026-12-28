"""OnecloudProvider: provision OneCloud VMs behind the provider contract.

Flow of :meth:`OnecloudProvider.create_nodes`:

1. resolve credentials and ``--custom-config``;
2. validate the VM configuration and build one :class:`~.plan.NodeSpec` per node;
3. resolve the VLAN, the image and the project of the site through the API;
4. deploy all VMs as one OneCloud cluster (``POST /clusters``); when the image
   is refused for the site another one is tried (at most
   :data:`MAX_IMAGE_ATTEMPTS`);
5. wait until every VM runs and has an address, check its extra data disks and
   compare the number of nodes with the layout.

The cluster request is never repeated and nothing is deleted by this method:
VMs that were created stay for debugging and are reported by the provisioner.

:meth:`OnecloudProvider.destroy_nodes` deletes the VMs of the clusters named
``<cluster>[-<env>]-<run id>`` and then the clusters.
"""

import re
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from cephforge.core.config import load_yaml_mapping
from cephforge.core.exceptions import NodeError, ValidationError
from cephforge.core.logger import get_logger
from cephforge.core.models import RolesContainer
from cephforge.providers.base import CloudProvider, DestroyResult, SSHSettings
from cephforge.providers.common import cluster_nodes, pick_run_nodes
from cephforge.providers.factory import register_provider
from cephforge.providers.onecloud import lookup
from cephforge.providers.onecloud.api import (
    OnecloudApi,
    OnecloudApiError,
    Waiter,
    cluster_id_of,
    cluster_name_of,
    vm_id,
    vm_ip,
    vm_name,
    vm_state,
)
from cephforge.providers.onecloud.config import OnecloudConfig
from cephforge.providers.onecloud.node import OnecloudNode, extra_disk_sizes
from cephforge.providers.onecloud.plan import (
    EXPLICIT_ARCHS,
    Deployment,
    NodeSpec,
    build_specs,
    cluster_name_matches,
    cluster_run_id,
    cluster_section,
    generate_cluster_name,
    node_keys,
    validate_vm_conf,
)

logger = get_logger("providers.onecloud.provider")

VM_READY_STATES = ("on", "running")
VM_TIMEOUT = 1800
MAX_IMAGE_ATTEMPTS = 5
DESTROY_TIMEOUT = 900
GONE_STATES = ("deleted", "terminated")
POST_CREATE_WAIT = 75

_VM_NODE_RE = re.compile(r"-node(\d+)$", re.I)


@register_provider
class OnecloudProvider(CloudProvider):
    """OneCloud provider."""

    name = "onecloud"
    post_create_wait_seconds = POST_CREATE_WAIT

    def __init__(
        self,
        cloud_cred: Optional[Dict[str, Any]] = None,
        custom_config: Optional[Dict[str, str]] = None,
        *,
        api: Optional[OnecloudApi] = None,
        waiter: Optional[Waiter] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        **_kwargs: Any,
    ) -> None:
        """Create the provider.

        Args:
            cloud_cred: Loaded ``--credentials`` mapping.
            custom_config: Parsed ``--custom-config`` values.
            api: Pre-built :class:`OnecloudApi` (tests); created from the
                resolved credentials otherwise.
            waiter: Wait helper of the VM polling (tests).
            sleep_fn: Sleep function of the default waiter (tests).

        Nothing is validated here; use :meth:`validate_credentials`.
        """
        self.cloud_cred = cloud_cred or {}
        self.custom_config = custom_config or {}
        self._api = api
        self._waiter = waiter or Waiter(sleep_fn=sleep_fn)
        self._config: Optional[OnecloudConfig] = None

    def _resolve_config(
        self, custom: Optional[Mapping[str, Any]] = None
    ) -> OnecloudConfig:
        """Return (and cache) the merged credentials and custom config."""
        if self._config is None:
            self._config = OnecloudConfig.from_sources(
                self.cloud_cred, self.custom_config if custom is None else custom
            )
        return self._config

    def validate_credentials(self) -> None:
        """Validate the credential file and the custom config.

        No API request is made.

        Raises:
            ValidationError: If a required key is missing or invalid.
        """
        self._resolve_config()

    def ssh_settings(self, vm_node: Any) -> SSHSettings:
        """Return the SSH settings of the nodes.

        OneCloud images only have ``ssh_user`` (default ``onecloud-user``),
        used for both the regular and the root access; the bootstrap key is
        the one-time key of that first login.
        """
        config = self._resolve_config()
        return SSHSettings(
            username=config.ssh_user,
            root_username=config.ssh_user,
            private_key_path=config.private_key_path,
            private_key_password=config.private_key_password,
            bootstrap_key_path=config.bootstrap_key_path,
            bootstrap_key_password=config.bootstrap_key_password,
        )

    def create_nodes(
        self,
        cluster_conf: Dict[str, Any],
        vm_conf: Dict[str, Any],
        run_id: str,
        instances_name: Optional[str],
        custom_config: Optional[Dict[str, str]],
    ) -> Dict[str, OnecloudNode]:
        """Create the VMs of one cluster.

        Args:
            cluster_conf: The ``ceph-cluster`` mapping (a mapping that wraps it
                under a ``ceph-cluster`` key is accepted as well).
            vm_conf: Loaded VM configuration; replaced by the file named in
                ``ceph-cluster.vm-conf`` when that key is set.
            run_id: Unique run id used in the VM names.
            instances_name: Optional ``--env`` name part of the VMs.
            custom_config: Parsed ``--custom-config`` (falls back to the value
                given to the constructor when None).

        Returns:
            ``{node key: OnecloudNode}`` in node order.

        Raises:
            ValidationError: On invalid configuration or no usable image or
                project (nothing was created).
            OnecloudApiError: When the API refuses the deployment.
            NodeError: When the VMs do not become ready in time or do not
                match the layout.
        """
        ceph_cluster = cluster_section(cluster_conf)
        config = self._resolve_config(custom_config)

        if ceph_cluster.get("vm-conf"):
            vm_conf = load_yaml_mapping(
                ceph_cluster["vm-conf"], "the cluster VM configuration"
            )
        deployment = validate_vm_conf(vm_conf, config)
        specs = build_specs(ceph_cluster, run_id, instances_name)

        api = self._api or OnecloudApi.from_config(config)
        logger.info(
            "Creating %d OneCloud VM(s) at site %s (resources=%s)",
            len(specs),
            deployment.site,
            deployment.resources,
        )
        cluster_name = generate_cluster_name(
            ceph_cluster.get("name") or "ceph", instances_name, run_id
        )
        cluster_id = self._deploy(api, deployment, specs, cluster_name)

        vms = self._wait_for_vms(api, cluster_id, specs)
        nodes: Dict[str, OnecloudNode] = {}
        for spec in specs:
            vm = vms.get(spec.vm_name)
            if vm is None:
                logger.warning("VM %s not found in the cluster response", spec.vm_name)
                continue
            self._check_disks(spec, vm, api)
            nodes[spec.node_key] = OnecloudNode(
                vm, api, node_id=spec.node_id, roles=spec.roles
            )

        if len(nodes) != len(specs):
            logger.error(
                "Mismatch in the number of VMs. Initiated: %d  Spawned: %d",
                len(specs),
                len(nodes),
            )
            raise NodeError("Required number of nodes not created")

        logger.info("Done creating OneCloud nodes")
        return nodes

    def destroy_nodes(
        self,
        cluster_conf: Dict[str, Any],
        instances_name: Optional[str],
        custom_config: Optional[Dict[str, str]],
        dry_run: bool = False,
    ) -> DestroyResult:
        """Destroy or preview destruction of the VMs of one cluster.

        The OneCloud clusters named ``<cluster>[-<env>]-<run id>`` (see
        :func:`~.plan.generate_cluster_name`) are matched. Their VMs are
        deleted, the deletion is awaited (:data:`DESTROY_TIMEOUT`) and the
        clusters are removed; a cluster the API cannot delete is left in place.

        Raises:
            NodeError: If a VM cannot be deleted or is still listed after the
                timeout.
            OnecloudApiError: When the API refuses a listing.
        """
        ceph_cluster = cluster_section(cluster_conf)
        config = self._resolve_config(custom_config)
        api = self._api or OnecloudApi.from_config(config)
        cluster_name = ceph_cluster.get("name") or "ceph"

        matching: List[Tuple[int, str, List[Dict[str, Any]]]] = []
        for cluster in api.list_clusters():
            name = cluster_name_of(cluster)
            cluster_id = cluster_id_of(cluster)
            if cluster_id is None or not cluster_name_matches(
                name, cluster_name, instances_name
            ):
                continue
            matching.append((cluster_id, name, api.list_cluster_vms(cluster_id)))

        vm_names = sorted(
            vm_name(vm) or str(vm_id(vm)) for _, _, vms in matching for vm in vms
        )
        if dry_run:
            logger.info(
                "Dry run: found %d cluster(s) with %d VM(s)",
                len(matching),
                len(vm_names),
            )
            return DestroyResult(vms=vm_names)

        logger.info(
            "Destroying %d VM(s) of %d OneCloud cluster(s)",
            len(vm_names),
            len(matching),
        )
        for cluster_id, name, vms in matching:
            self._destroy_cluster(api, cluster_id, name, vms)
        logger.info("Done destroying OneCloud VMs")
        return DestroyResult(vms=vm_names)

    def discover_nodes(
        self,
        cluster_conf: Dict[str, Any],
        instances_name: Optional[str],
        custom_config: Optional[Dict[str, str]],
        run_id: Optional[str] = None,
    ) -> Tuple[str, Dict[str, OnecloudNode]]:
        """Find the VMs of one cluster; nothing is changed.

        The VMs belong to the OneCloud cluster ``<cluster>[-<env>]-<run id>``
        and are named ``...-node<N>``.

        Raises:
            ValidationError: On an invalid topology or when the VMs of several
                runs exist and ``run_id`` is not given.
            NodeError: When a node of the topology has no VM or a VM has no id.
            OnecloudApiError: When the API refuses a request.
        """
        ceph_cluster = cluster_section(cluster_conf)
        config = self._resolve_config(custom_config)
        keys = node_keys(ceph_cluster)
        if not keys:
            raise ValidationError("The ceph-cluster section defines no nodes.")

        api = self._api or OnecloudApi.from_config(config)
        cluster_name = ceph_cluster.get("name") or "ceph"

        runs: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for cluster in api.list_clusters():
            found_id = cluster_run_id(
                cluster_name_of(cluster), cluster_name, instances_name
            )
            cluster_id = cluster_id_of(cluster)
            if found_id is None or cluster_id is None:
                continue
            vms: Dict[str, Dict[str, Any]] = {}
            for vm in api.list_cluster_vms(cluster_id):
                match = _VM_NODE_RE.search(vm_name(vm))
                if match and vm_state(vm) not in GONE_STATES:
                    vms[f"node{int(match.group(1))}"] = vm
            if vms:
                runs.setdefault(found_id, {}).update(vms)
        found_run, found = pick_run_nodes(runs, keys, run_id)

        cluster_node_map = cluster_nodes(ceph_cluster)
        nodes: Dict[str, OnecloudNode] = {}
        for key in keys:
            vm = found[key]
            vmid = vm_id(vm)
            if vmid is None:
                raise NodeError(f"VM {vm_name(vm) or key} has no id.")
            vm.update(api.get_vm(vmid))
            node_dict = cluster_node_map.get(key) or {}
            nodes[key] = OnecloudNode(
                vm,
                api,
                node_id=str(node_dict.get("id") or key),
                roles=RolesContainer(node_dict.get("role")),
            )
        logger.info("Found %d OneCloud node(s) of run %s", len(nodes), found_run)
        return found_run, nodes

    def _destroy_cluster(
        self,
        api: OnecloudApi,
        cluster_id: int,
        name: str,
        vms: List[Dict[str, Any]],
    ) -> None:
        """Delete the VMs of a cluster, wait until they are gone, then the cluster."""
        for vm in vms:
            vmid = vm_id(vm)
            if vmid is None:
                raise NodeError(f"VM {vm_name(vm) or '?'} has no id; cannot delete it.")
            try:
                api.delete_vm(vmid)
            except OnecloudApiError as exc:
                raise NodeError(f"Failed to remove {vm_name(vm) or vmid}.") from exc

        def gone(_attempt: int) -> bool:
            try:
                left = api.list_cluster_vms(cluster_id)
            except OnecloudApiError:
                return False
            return all(vm_state(vm) in GONE_STATES for vm in left)

        if not self._waiter.wait(gone, DESTROY_TIMEOUT):
            raise NodeError(
                f"The VMs of cluster {name} are still listed after {DESTROY_TIMEOUT}s."
            )
        try:
            api.delete_cluster(cluster_id)
        except OnecloudApiError as exc:
            if exc.status not in (405, 501):
                raise NodeError(f"Failed to remove cluster {name}.") from exc
            logger.info("The API cannot delete cluster %s; it is left in place", name)

    @staticmethod
    def _deploy(
        api: OnecloudApi,
        deployment: Deployment,
        specs: List[NodeSpec],
        cluster_name: str,
    ) -> int:
        """Resolve the site resources and create the cluster; return its id."""
        vlan = lookup.resolve_vlan(api, deployment.site, deployment.vlan)
        virtual_machines = []
        for spec in specs:
            entry: Dict[str, Any] = {
                "vmname": spec.vm_name,
                "vmnotes": f"cephforge node {spec.node_key}",
            }
            if spec.disk_sizes:
                entry["disks"] = [{"size_gb": size} for size in spec.disk_sizes]
            virtual_machines.append(entry)

        excluded: List[int] = []
        for _ in range(MAX_IMAGE_ATTEMPTS):
            image_id = lookup.resolve_image(
                api,
                deployment.site,
                deployment.image_id,
                arch=deployment.arch,
                os_name=deployment.os_name,
                version=deployment.version,
                exclude=excluded,
            )
            project_id = lookup.resolve_project(
                api, deployment.site, deployment.project_id
            )
            body: Dict[str, Any] = {
                "name": cluster_name,
                "virtualMachines": virtual_machines,
                "imageID": image_id,
                "resources": deployment.resources,
                "projectID": project_id,
                "site": deployment.site,
                "groupID": deployment.group_id,
            }
            if vlan is not None:
                body["VLAN"] = vlan
            if deployment.arch in EXPLICIT_ARCHS:
                body["arch"] = deployment.arch

            logger.info("Deploying OneCloud cluster %s", cluster_name)
            try:
                cluster_id = api.create_cluster(body)
            except OnecloudApiError as exc:
                if exc.image_rejected and image_id not in excluded:
                    excluded.append(image_id)
                    logger.warning(
                        "image_id %s was rejected at %s; trying another image",
                        image_id,
                        deployment.site,
                    )
                    continue
                raise
            logger.info("OneCloud cluster %s created (id %s)", cluster_name, cluster_id)
            return cluster_id
        raise NodeError(
            f"No image was accepted at site {deployment.site} after "
            f"{MAX_IMAGE_ATTEMPTS} attempts."
        )

    def _wait_for_vms(
        self, api: OnecloudApi, cluster_id: int, specs: List[NodeSpec]
    ) -> Dict[str, Dict[str, Any]]:
        """Poll until every VM of the layout runs and has an address.

        Returns:
            ``{vm name: VM mapping}`` of the last poll.

        Raises:
            NodeError: If the VMs are not ready within :data:`VM_TIMEOUT`.
        """
        expected = {spec.vm_name for spec in specs}
        found: Dict[str, Dict[str, Any]] = {}

        def ready(attempt: int) -> bool:
            nonlocal found
            try:
                listed = api.list_cluster_vms(cluster_id)
            except OnecloudApiError as exc:
                logger.warning("Cannot list the VMs of cluster %s: %s", cluster_id, exc)
                return False
            found = {vm_name(vm): vm for vm in listed if vm_name(vm) in expected}
            running = [
                name
                for name, vm in found.items()
                if vm_state(vm) in VM_READY_STATES and vm_ip(vm)
            ]
            if len(running) == len(expected):
                return True
            logger.info(
                "Waiting for VMs (%d/%d ready, %d/%d found)",
                len(running),
                len(expected),
                len(found),
                len(expected),
            )
            return False

        if not self._waiter.wait(ready, VM_TIMEOUT):
            raise NodeError(
                f"The VMs of cluster {cluster_id} are not ready within "
                f"{VM_TIMEOUT}s ({len(found)}/{len(expected)} found); they were "
                "not deleted."
            )
        return found

    @staticmethod
    def _check_disks(spec: NodeSpec, vm: Dict[str, Any], api: OnecloudApi) -> None:
        """Check that the extra disks of the VM match the request.

        The details of the VM (``GET /vm/{id}``) are read for the comparison.

        Raises:
            NodeError: If the disks are missing or differ in size or order.
        """
        vmid = vm.get("vmid") if vm.get("vmid") is not None else vm.get("vmID")
        if vmid is None:
            raise NodeError(f"VM {spec.vm_name} has no id; cannot check its disks.")
        vm.update(api.get_vm(int(vmid)))
        actual = extra_disk_sizes(vm) or []
        if actual != spec.disk_sizes:
            raise NodeError(
                f"VM {spec.vm_name} extra disks mismatch: requested "
                f"{spec.disk_sizes}, found {actual}."
            )


__all__: Tuple[str, ...] = ("OnecloudProvider",)
