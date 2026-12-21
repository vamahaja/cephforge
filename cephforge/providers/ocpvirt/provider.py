"""OcpVirtProvider: provision KubeVirt VMs and DataVolumes on OCP Virtualization.

Flow of :meth:`OcpVirtProvider.create_nodes`:

1. resolve credentials + namespace config and the ``--custom-config`` values;
2. validate the VM configuration and the VM sizing (instance type or cpu+memory);
3. pre-check LimitRange / ResourceQuota for the whole layout;
4. create the blank data DataVolumes in batches (``pvc_batch_size``);
5. create the VMs in batches (``vm_batch_size``), each with a retry around the
   per-node setup (a soft error deletes the VM and its volumes first);
6. compare the number of created nodes with the layout.

When a step fails, the pre-created DataVolumes of nodes that were not created
are deleted again. VMs that were created successfully and any pre-existing
resources are never deleted by this method.
"""

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from cephforge.core.config import load_yaml_mapping
from cephforge.core.exceptions import NodeError, ProviderError, ValidationError
from cephforge.core.logger import get_logger
from cephforge.core.models import RolesContainer
from cephforge.providers.base import CloudProvider, DestroyResult, SSHSettings
from cephforge.providers.common import (
    generate_node_name,
    parse_node_name,
    pick_run_nodes,
    retry,
    run_in_batches,
)
from cephforge.providers.factory import register_provider
from cephforge.providers.ocpvirt.api import (
    POLL_INTERVAL,
    POLL_TIMEOUT,
    KubeApi,
    KubeApiError,
    Poller,
)
from cephforge.providers.ocpvirt.config import OcpVirtConfig, OcpVirtCustomConfig
from cephforge.providers.ocpvirt.node import (
    KUBEVIRT_GROUP,
    KUBEVIRT_VERSION,
    VM_PLURAL,
    OcpVirtNode,
)
from cephforge.providers.ocpvirt.quota import QuotaChecker
from cephforge.providers.ocpvirt.resources import (
    CDI_GROUP,
    CDI_VERSION,
    cloudinit_secret_name,
    datavolume_names_from_vm,
    non_root_datavolume_names,
    sanitize_k8s_name,
)
from cephforge.providers.ocpvirt.sizing import (
    VmSizing,
    apply_vm_profile,
    node_entries,
    validate_vm_conf,
)
from cephforge.providers.ocpvirt.volumes import (
    DATAVOLUME_PLURAL,
    DataVolumeManager,
)

logger = get_logger("providers.ocpvirt.provider")

SSH_USERNAME = "cephuser"
RETRY_EXCEPTIONS = (NodeError, ProviderError)
RETRY_TRIES = 3
RETRY_DELAY = 10


@dataclass
class _NodeJob:
    """Work item of one VM; ``repr`` only shows the node key (no cloud-init)."""

    node_key: str
    node_name: str
    node_id: str
    roles: RolesContainer
    image_name: str
    no_of_volumes: int
    disk_size: Any
    volume_names: List[str] = field(default_factory=list)
    cloud_data: str = field(default="", repr=False)

    def __repr__(self) -> str:
        return f"node {self.node_key}"


@dataclass
class _VolumeJob:
    """Work item of one blank DataVolume."""

    node_key: str
    name: str
    size_gib: Any

    def __repr__(self) -> str:
        return f"volume {self.name}"


@register_provider
class OcpVirtProvider(CloudProvider):
    """OCP Virtualization (KubeVirt) provider."""

    name = "ocpvirt"

    def __init__(
        self,
        cloud_cred: Optional[Dict[str, Any]] = None,
        custom_config: Optional[Dict[str, str]] = None,
        *,
        conf_dir: Optional[Path] = None,
        api: Optional[KubeApi] = None,
        poller: Optional[Poller] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        **_kwargs: Any,
    ) -> None:
        """Create the provider.

        Args:
            cloud_cred: Loaded ``--credentials`` mapping.
            custom_config: Parsed ``--custom-config`` values.
            conf_dir: Directory of the ``<ocpvirt_namespace>.yaml`` files
                (default: the repository ``conf/providers/ocpvirt``).
            api: Pre-built :class:`KubeApi` (tests); created from the
                resolved credentials otherwise.
            poller: Wait helper shared by the nodes (tests).
            sleep_fn: Sleep function of the retry backoff (tests).

        Nothing is validated here; use :meth:`validate_credentials`.
        """
        self.cloud_cred = cloud_cred or {}
        self.custom_config = custom_config or {}
        self._conf_dir = conf_dir
        self._api = api
        self._poller = poller
        self._sleep = sleep_fn
        self._config: Optional[OcpVirtConfig] = None

    def _resolve_config(self, custom: OcpVirtCustomConfig) -> OcpVirtConfig:
        """Return (and cache) the merged credentials + namespace config."""
        if self._config is None:
            self._config = OcpVirtConfig.from_sources(
                self.cloud_cred, custom.namespace_name, self._conf_dir
            )
        return self._config

    def validate_credentials(self) -> None:
        """Validate the credential file, the namespace config and custom config.

        No API request is made.

        Raises:
            ValidationError: If a required key is missing or invalid.
        """
        custom = OcpVirtCustomConfig.from_mapping(self.custom_config)
        self._resolve_config(custom)

    def ssh_settings(self, vm_node: Any) -> SSHSettings:
        """Return ``cephuser`` and the ``private_key_path`` of the credentials."""
        custom = OcpVirtCustomConfig.from_mapping(self.custom_config)
        config = self._resolve_config(custom)
        return SSHSettings(
            username=SSH_USERNAME, private_key_path=config.private_key_path
        )

    def create_nodes(
        self,
        cluster_conf: Dict[str, Any],
        vm_conf: Dict[str, Any],
        run_id: str,
        instances_name: Optional[str],
        custom_config: Optional[Dict[str, str]],
    ) -> Dict[str, OcpVirtNode]:
        """Create the VMs of one cluster.

        Args:
            cluster_conf: The ``ceph-cluster`` mapping (a mapping that wraps it
                under a ``ceph-cluster`` key is accepted as well).
            vm_conf: Loaded VM configuration; replaced by the file named in
                ``ceph-cluster.vm-conf`` when that key is set.
            run_id: Unique run id used in the VM names.
            instances_name: Optional name part of the VMs.
            custom_config: Parsed ``--custom-config`` (falls back to the value
                given to the constructor when None).

        Returns:
            ``{node key: OcpVirtNode}`` in cluster-conf order.

        Raises:
            ValidationError: On invalid configuration (nothing was created).
            ProviderError: When the quota is insufficient.
            NodeError: When a VM or DataVolume cannot be created or the number
                of created nodes does not match the layout.
        """
        ceph_cluster = self._cluster_section(cluster_conf)
        overrides = self.custom_config if custom_config is None else custom_config
        custom = OcpVirtCustomConfig.from_mapping(overrides)
        config = self._resolve_config(custom)
        api = self._api or KubeApi.from_config(config)

        logger.info(
            "Creating OCP Virtualization instances (pvc_batch_size=%s, "
            "vm_batch_size=%s, %s)",
            custom.pvc_batch_size,
            custom.vm_batch_size,
            (
                f"cpu={custom.cpu}, memory={custom.memory}"
                if custom.custom_sizing
                else f"profile={custom.profile}"
            ),
        )

        if ceph_cluster.get("vm-conf"):
            vm_conf = load_yaml_mapping(
                ceph_cluster["vm-conf"], "the cluster VM configuration"
            )
        params = validate_vm_conf(vm_conf, ceph_cluster, config)

        quota = QuotaChecker(api, config.namespace, config.storage_class)
        sizing = apply_vm_profile(custom, config, api, quota)

        entries = node_entries(ceph_cluster)
        if not entries:
            raise ValidationError("The ceph-cluster section defines no nodes.")
        self._check_quota(quota, entries, config, sizing)

        jobs = self._build_jobs(
            ceph_cluster, entries, params, config, run_id, instances_name
        )
        volumes = DataVolumeManager(api, config, poller=self._poller)
        created: Dict[str, OcpVirtNode] = {}
        lock = threading.Lock()
        setup = retry(
            RETRY_EXCEPTIONS,
            tries=RETRY_TRIES,
            delay=RETRY_DELAY,
            sleep_fn=self._sleep,
        )(self._setup_node)

        def create_vm(job: _NodeJob) -> None:
            node = setup(job, config, api, sizing, volumes)
            with lock:
                created[job.node_key] = node

        try:
            self._create_volumes(jobs, custom.pvc_batch_size, volumes)
            logger.info(
                "Creating %d VirtualMachine(s) in batches of %d",
                len(jobs),
                custom.vm_batch_size,
            )
            run_in_batches(jobs, custom.vm_batch_size, create_vm)
        except Exception:
            leftovers = [
                name
                for job in jobs
                if job.node_key not in created
                for name in job.volume_names
            ]
            volumes.cleanup(leftovers)
            raise

        if len(created) != len(jobs):
            logger.error(
                "Mismatch in the number of VMs. Initiated: %d  Spawned: %d",
                len(jobs),
                len(created),
            )
            raise NodeError("Required number of nodes not created")

        logger.info("Done creating OCP Virt nodes")
        return {job.node_key: created[job.node_key] for job in jobs}

    def destroy_nodes(
        self,
        cluster_conf: Dict[str, Any],
        instances_name: Optional[str],
        custom_config: Optional[Dict[str, str]],
        dry_run: bool = False,
    ) -> DestroyResult:
        """Destroy or preview destruction of all resources for one cluster."""
        ceph_cluster = self._cluster_section(cluster_conf)
        overrides = self.custom_config if custom_config is None else custom_config
        custom = OcpVirtCustomConfig.from_mapping(overrides)
        config = self._resolve_config(custom)
        api = self._api or KubeApi.from_config(config)
        poller = self._poller or Poller(POLL_INTERVAL)
        prefix = self._name_prefix(ceph_cluster, instances_name)

        # Discover matching VirtualMachines
        vm_items = api.list_objects(
            KUBEVIRT_GROUP, KUBEVIRT_VERSION, VM_PLURAL, namespace=config.namespace
        )
        matching_vms = [
            vm
            for vm in vm_items
            if (vm.get("metadata", {}).get("name") or "").startswith(prefix)
        ]
        vm_names = [vm["metadata"]["name"] for vm in matching_vms]

        # Discover associated DataVolumes from VMs and namespace
        vol_names_set = set()
        secret_names_set = set()
        for vm in matching_vms:
            vm_name = vm["metadata"]["name"]
            for dv_name in datavolume_names_from_vm(vm):
                vol_names_set.add(dv_name)
            secret_names_set.add(cloudinit_secret_name(vm_name))

        # Also discover any orphaned DataVolumes matching prefix
        dv_items = api.list_objects(
            CDI_GROUP, CDI_VERSION, DATAVOLUME_PLURAL, namespace=config.namespace
        )
        for dv in dv_items:
            dv_name = dv.get("metadata", {}).get("name") or ""
            if dv_name.startswith(prefix):
                vol_names_set.add(dv_name)

        sorted_vms = sorted(vm_names)
        sorted_vols = sorted(vol_names_set)
        sorted_secrets = sorted(secret_names_set)

        if dry_run:
            logger.info(
                "Dry run: found %d VM(s), %d volume(s), %d secret(s) in %s",
                len(sorted_vms),
                len(sorted_vols),
                len(sorted_secrets),
                config.namespace,
            )
            return DestroyResult(
                vms=sorted_vms, volumes=sorted_vols, secrets=sorted_secrets
            )

        logger.info(
            "Destroying %d VM(s), %d volume(s), %d secret(s) in %s",
            len(sorted_vms),
            len(sorted_vols),
            len(sorted_secrets),
            config.namespace,
        )

        def delete_vm(name: str) -> None:
            try:
                api.delete_object(
                    KUBEVIRT_GROUP,
                    KUBEVIRT_VERSION,
                    VM_PLURAL,
                    config.namespace,
                    name,
                )
            except KubeApiError as exc:
                if exc.status != 404:
                    raise NodeError(f"Failed to delete {name}.") from exc

        if sorted_vms:
            run_in_batches(sorted_vms, custom.vm_batch_size, delete_vm)

            for name in sorted_vms:

                def check(_attempt: int, _name: str = name) -> bool:
                    return (
                        api.get_object(
                            KUBEVIRT_GROUP,
                            KUBEVIRT_VERSION,
                            VM_PLURAL,
                            _name,
                            namespace=config.namespace,
                        )
                        is None
                    )

                poller.wait(check, POLL_TIMEOUT)

        for dv_name in sorted_vols:
            try:
                api.delete_object(
                    CDI_GROUP,
                    CDI_VERSION,
                    DATAVOLUME_PLURAL,
                    config.namespace,
                    dv_name,
                )
            except KubeApiError as exc:
                if exc.status != 404:
                    logger.warning("Deleting DataVolume %s failed (%s)", dv_name, exc)

        for secret_name in sorted_secrets:
            try:
                api.delete_secret(secret_name, config.namespace)
            except KubeApiError as exc:
                if exc.status != 404:
                    logger.warning("Deleting secret %s failed (%s)", secret_name, exc)

        logger.info("Done destroying OCP Virt nodes")
        return DestroyResult(
            vms=sorted_vms, volumes=sorted_vols, secrets=sorted_secrets
        )

    def discover_nodes(
        self,
        cluster_conf: Dict[str, Any],
        instances_name: Optional[str],
        custom_config: Optional[Dict[str, str]],
        run_id: Optional[str] = None,
    ) -> Tuple[str, Dict[str, OcpVirtNode]]:
        """Find the VirtualMachines of one cluster; nothing is changed.

        The VMs are named ``<cluster>-<env>-<run id>-node<N>`` (see
        :func:`~cephforge.providers.common.generate_node_name`).

        Raises:
            ValidationError: On an invalid topology or when the VMs of several
                runs exist and ``run_id`` is not given.
            NodeError: When a node of the topology has no VM.
        """
        ceph_cluster = self._cluster_section(cluster_conf)
        overrides = self.custom_config if custom_config is None else custom_config
        custom = OcpVirtCustomConfig.from_mapping(overrides)
        config = self._resolve_config(custom)
        api = self._api or KubeApi.from_config(config)

        entries = node_entries(ceph_cluster)
        if not entries:
            raise ValidationError("The ceph-cluster section defines no nodes.")
        prefix = self._name_prefix(ceph_cluster, instances_name)

        runs: Dict[str, Dict[str, Any]] = {}
        for vm in api.list_objects(
            KUBEVIRT_GROUP, KUBEVIRT_VERSION, VM_PLURAL, namespace=config.namespace
        ):
            parsed = parse_node_name(
                (vm.get("metadata") or {}).get("name") or "", prefix
            )
            if parsed:
                runs.setdefault(parsed[0], {})[parsed[1]] = vm

        keys = [f"node{idx}" for idx in range(1, len(entries) + 1)]
        found_run, found = pick_run_nodes(runs, keys, run_id)

        nodes: Dict[str, OcpVirtNode] = {}
        for key, node_dict in zip(keys, entries, strict=True):
            node = OcpVirtNode(
                config,
                api,
                node_id=str(node_dict.get("id") or key),
                roles=node_dict.get("role"),
                poller=self._poller,
            )
            node.attach(found[key])
            nodes[key] = node
        logger.info("Found %d OCP Virt node(s) of run %s", len(nodes), found_run)
        return found_run, nodes

    @staticmethod
    def _name_prefix(
        ceph_cluster: Mapping[str, Any], instances_name: Optional[str]
    ) -> str:
        """Return ``<cluster>-[<env>-]`` as the VM names start (sanitized)."""
        cluster_name = sanitize_k8s_name(ceph_cluster.get("name") or "ceph")
        if instances_name:
            return f"{cluster_name}-{sanitize_k8s_name(instances_name)}-"
        return f"{cluster_name}-"

    @staticmethod
    def _cluster_section(cluster_conf: Mapping[str, Any]) -> Mapping[str, Any]:
        """Return the ``ceph-cluster`` mapping from either accepted shape."""
        section = cluster_conf.get("ceph-cluster", cluster_conf)
        if not isinstance(section, Mapping):
            raise ValidationError("The ceph-cluster section must be a mapping.")
        return section

    @staticmethod
    def _check_quota(
        quota: QuotaChecker,
        entries: List[Dict[str, Any]],
        config: OcpVirtConfig,
        sizing: VmSizing,
    ) -> None:
        """Run the PVC/storage/CPU/memory quota pre-checks."""
        try:
            compute = quota.estimate_compute(
                len(entries),
                cpu=sizing.cpu,
                memory=sizing.memory,
                instancetype=sizing.instancetype,
            )
        except ProviderError as exc:
            # Best effort: the profile was validated already; PVC/storage still run.
            logger.warning("Skipping the CPU/memory quota pre-check: %s", exc)
            compute = {"cpu_millicores": 0, "memory_bytes": 0}
        quota.ensure_quota(
            pvc_needed=quota.estimate_pvc_requirement(entries),
            storage_bytes=quota.estimate_storage_bytes(entries, config.root_disk_size),
            cpu_millicores=compute["cpu_millicores"],
            memory_bytes=compute["memory_bytes"],
        )

    @staticmethod
    def _build_jobs(
        ceph_cluster: Mapping[str, Any],
        entries: List[Dict[str, Any]],
        params: Any,
        config: OcpVirtConfig,
        run_id: str,
        instances_name: Optional[str],
    ) -> List[_NodeJob]:
        """Return one job per ``nodeN`` entry (names, roles, volumes, image)."""
        jobs: List[_NodeJob] = []
        for idx, node_dict in enumerate(entries, start=1):
            node_key = f"node{idx}"
            roles = RolesContainer(node_dict.get("role"))
            node_name = generate_node_name(
                ceph_cluster.get("name") or "ceph",
                instances_name,
                run_id,
                node_key,
                roles,
            )
            count = int(node_dict.get("no-of-volumes") or 0)

            image_name = params.image_name
            node_image = node_dict.get("image-name")
            if isinstance(node_image, Mapping):
                node_image = node_image.get("ocpvirt")
            if node_image:
                image_name = config.resolve_image(node_image)

            jobs.append(
                _NodeJob(
                    node_key=node_key,
                    node_name=node_name,
                    node_id=str(node_dict.get("id") or node_key),
                    roles=roles,
                    image_name=image_name,
                    no_of_volumes=count,
                    disk_size=node_dict.get("disk-size") if count else 0,
                    volume_names=non_root_datavolume_names(node_name, count),
                    cloud_data=str(node_dict.get("cloud-data") or params.cloud_data),
                )
            )
        return jobs

    @staticmethod
    def _create_volumes(
        jobs: List[_NodeJob], batch_size: int, volumes: DataVolumeManager
    ) -> None:
        """Create all blank data DataVolumes in batches."""
        pvc_jobs = [
            _VolumeJob(job.node_key, name, job.disk_size)
            for job in jobs
            for name in job.volume_names
        ]
        if not pvc_jobs:
            return
        logger.info(
            "Creating %d non-root DataVolume(s) in batches of %d",
            len(pvc_jobs),
            batch_size,
        )
        run_in_batches(
            pvc_jobs,
            batch_size,
            lambda job: volumes.ensure_blank(job.name, job.size_gib),
        )

    def _setup_node(
        self,
        job: _NodeJob,
        config: OcpVirtConfig,
        api: KubeApi,
        sizing: VmSizing,
        volumes: DataVolumeManager,
    ) -> OcpVirtNode:
        """Create one VM; wrapped by the retry decorator.

        A soft error (NodeError/ProviderError) deletes the VM (and with it the
        pre-created volumes) before the error propagates to the retry, which
        re-creates the missing volumes on the next attempt.
        """
        node = OcpVirtNode(
            config, api, node_id=job.node_id, roles=job.roles, poller=self._poller
        )
        # Volumes are normally present already; this re-creates them on a retry.
        for name in job.volume_names:
            volumes.ensure_blank(name, job.disk_size)
        try:
            node.create(
                job.node_name,
                job.image_name,
                job.cloud_data,
                job.volume_names,
                sizing,
            )
        except RETRY_EXCEPTIONS as exc:
            logger.warning(
                "Creating %s failed (%s); cleaning up before a retry",
                job.node_key,
                type(exc).__name__,
            )
            logger.debug("Create failure detail", exc_info=True)
            self._discard(node, volumes, job)
            raise
        return node

    @staticmethod
    def _discard(node: OcpVirtNode, volumes: DataVolumeManager, job: _NodeJob) -> None:
        """Delete the VM of a failed attempt, or just its volumes if absent."""
        try:
            if node.node is not None:
                node.delete()
        except Exception:
            logger.warning("Cleanup of %s failed; details at debug level", job.node_key)
            logger.debug("Cleanup failure detail", exc_info=True)
        finally:
            volumes.cleanup(job.volume_names)


__all__: Tuple[str, ...] = ("OcpVirtProvider", "SSH_USERNAME")
