"""IbmcProvider: provision IBM Cloud VPC instances behind the provider contract.

Flow of :meth:`IbmcProvider.create_nodes`:

1. resolve credentials, platform file and ``--custom-config``;
2. validate the VM configuration and build one :class:`~.plan.NodeSpec` per node;
3. preflight: resolve every VPC, subnet, security group, image, SSH key and the
   DNS zone once, so configuration errors surface before anything is created;
4. create the instances concurrently (``ibmc_max_workers`` at a time, starts
   spaced by ``ibmc_spawn_interval``), each per-node setup wrapped in a retry
   (a soft error removes what that attempt created before it is retried);
5. compare the number of created nodes with the layout.

Instances that were created successfully and any pre-existing resources are
never deleted by this method; a name that already exists is an error.
"""

import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from cephforge.core.config import load_yaml_mapping
from cephforge.core.exceptions import NodeError, ProviderError, ValidationError
from cephforge.core.logger import get_logger
from cephforge.core.models import RolesContainer
from cephforge.providers.base import CloudProvider, DestroyResult, SSHSettings
from cephforge.providers.common import (
    cluster_nodes,
    parse_node_name,
    pick_run_nodes,
    retry,
    run_in_batches,
    sanitize_hostname_part,
)
from cephforge.providers.factory import register_provider
from cephforge.providers.ibmc.api import IbmcApi, IbmcApiError, Waiter
from cephforge.providers.ibmc.config import IbmcConfig
from cephforge.providers.ibmc.dns import DnsRecords
from cephforge.providers.ibmc.lookup import ResourceResolver
from cephforge.providers.ibmc.node import IbmcNode
from cephforge.providers.ibmc.plan import (
    NodeSpec,
    build_specs,
    cluster_section,
    node_keys,
    validate_vm_conf,
)

logger = get_logger("providers.ibmc.provider")

SSH_USERNAME = "cephuser"
RETRY_EXCEPTIONS = (NodeError, ProviderError)
RETRY_TRIES = 3
RETRY_DELAY = 10


class _Pacer:
    """Space the starts of the workers by a constant interval."""

    def __init__(
        self,
        interval: float,
        sleep_fn: Callable[[float], None],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._interval = interval
        self._sleep = sleep_fn
        self._clock = clock
        self._lock = threading.Lock()
        self._next = 0.0
        self._started = False

    def wait(self) -> None:
        """Block until this worker may start (the first one never waits)."""
        with self._lock:
            now = self._clock()
            if not self._started:
                self._started = True
                self._next = now + self._interval
                return
            delay = max(0.0, self._next - now)
            self._next = max(now, self._next) + self._interval
        if delay:
            self._sleep(delay)


@register_provider
class IbmcProvider(CloudProvider):
    """IBM Cloud VPC provider."""

    name = "ibmc"

    def __init__(
        self,
        cloud_cred: Optional[Dict[str, Any]] = None,
        custom_config: Optional[Dict[str, str]] = None,
        *,
        conf_dir: Optional[Path] = None,
        api: Optional[IbmcApi] = None,
        waiter: Optional[Waiter] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        choice_fn: Optional[Callable[[Any], str]] = None,
        resolve_hostname: Optional[Callable[[str], Optional[str]]] = None,
        **_kwargs: Any,
    ) -> None:
        """Create the provider.

        Args:
            cloud_cred: Loaded ``--credentials`` mapping.
            custom_config: Parsed ``--custom-config`` values.
            conf_dir: Directory of the ``<ibmc_vpc>.yaml`` platform files
                (default: the repository ``conf/providers/ibmc``).
            api: Pre-built :class:`IbmcApi` (tests); created from the resolved
                credentials otherwise.
            waiter: Wait helper shared by the nodes (tests).
            sleep_fn: Sleep function of the retry backoff and spawn pacing.
            choice_fn: Picks the datacenter of the run (tests).
            resolve_hostname: ``ip -> hostname`` lookup of the nodes (tests).

        Nothing is validated here; use :meth:`validate_credentials`.
        """
        self.cloud_cred = cloud_cred or {}
        self.custom_config = custom_config or {}
        self._conf_dir = conf_dir
        self._api = api
        self._waiter = waiter
        self._sleep = sleep_fn
        self._choice_fn = choice_fn
        self._resolve_hostname = resolve_hostname
        self._config: Optional[IbmcConfig] = None

    def _resolve_config(self, custom: Optional[Mapping[str, Any]] = None) -> IbmcConfig:
        """Return (and cache) the merged credentials, platform and custom config."""
        if self._config is None:
            kwargs: Dict[str, Any] = {}
            if self._choice_fn is not None:
                kwargs["choice_fn"] = self._choice_fn
            self._config = IbmcConfig.from_sources(
                self.cloud_cred,
                self.custom_config if custom is None else custom,
                self._conf_dir,
                **kwargs,
            )
        return self._config

    def validate_credentials(self) -> None:
        """Validate the credential file, the platform file and the custom config.

        No API request is made.

        Raises:
            ValidationError: If a required key is missing or invalid.
        """
        self._resolve_config()

    def ssh_settings(self, vm_node: Any) -> SSHSettings:
        """Return ``cephuser`` and the ``private_key_path`` of the credentials."""
        config = self._resolve_config()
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
    ) -> Dict[str, IbmcNode]:
        """Create the instances of one cluster.

        Args:
            cluster_conf: The ``ceph-cluster`` mapping (a mapping that wraps it
                under a ``ceph-cluster`` key is accepted as well).
            vm_conf: Loaded VM configuration; replaced by the file named in
                ``ceph-cluster.vm-conf`` when that key is set.
            run_id: Unique run id used in the instance names.
            instances_name: Optional name part of the instances.
            custom_config: Parsed ``--custom-config`` (falls back to the value
                given to the constructor when None).

        Returns:
            ``{node key: IbmcNode}`` in node order.

        Raises:
            ValidationError: On invalid configuration or unknown resource
                names (nothing was created).
            NodeError: When an instance cannot be created or the number of
                created nodes does not match the layout.
        """
        ceph_cluster = cluster_section(cluster_conf)
        config = self._resolve_config(custom_config)

        if ceph_cluster.get("vm-conf"):
            vm_conf = load_yaml_mapping(
                ceph_cluster["vm-conf"], "the cluster VM configuration"
            )
        params = validate_vm_conf(vm_conf, ceph_cluster, config)
        specs = build_specs(ceph_cluster, params, config, run_id, instances_name)

        logger.info(
            "Creating IBM Cloud instances (max_workers=%d, spawn_interval=%gs)",
            config.max_workers,
            config.spawn_interval,
        )

        api = self._api or IbmcApi.from_config(config, self._sleep)
        resolver = ResourceResolver(api, config.vpc_name)
        dns = DnsRecords(api, config.dns_zone_name, config.dns_svc_id, self._sleep)
        self._preflight(specs, resolver, dns)

        pacer = _Pacer(config.spawn_interval, self._sleep)
        created: Dict[str, IbmcNode] = {}
        lock = threading.Lock()
        setup = retry(
            RETRY_EXCEPTIONS,
            tries=RETRY_TRIES,
            delay=RETRY_DELAY,
            sleep_fn=self._sleep,
        )(self._setup_node)

        def create_vm(spec: NodeSpec) -> None:
            pacer.wait()
            node = setup(spec, config, api, resolver, dns)
            with lock:
                created[spec.node_key] = node

        run_in_batches(specs, config.max_workers, create_vm)

        if len(created) != len(specs):
            logger.error(
                "Mismatch in the number of instances. Initiated: %d  Spawned: %d",
                len(specs),
                len(created),
            )
            raise NodeError("Required number of nodes not created")

        logger.info("Done creating IBM Cloud nodes")
        return {spec.node_key: created[spec.node_key] for spec in specs}

    def destroy_nodes(
        self,
        cluster_conf: Dict[str, Any],
        instances_name: Optional[str],
        custom_config: Optional[Dict[str, str]],
        dry_run: bool = False,
    ) -> DestroyResult:
        """Destroy or preview destruction of all resources for one cluster."""
        ceph_cluster = cluster_section(cluster_conf)
        config = self._resolve_config(custom_config)
        api = self._api or IbmcApi.from_config(config, sleep_fn=self._sleep)
        waiter = self._waiter or Waiter(sleep_fn=self._sleep)
        dns = DnsRecords(
            api, config.dns_zone_name, config.dns_svc_id, sleep_fn=self._sleep
        )
        resolver = ResourceResolver(api, config.vpc_name)
        vpc_id = resolver.vpc_id()
        prefix = self._name_prefix(ceph_cluster, instances_name)

        # List all instances in the VPC and match prefix
        matching_instances = [
            inst
            for inst in self._vpc_instances(api, config, vpc_id)
            if (inst.get("name") or "").startswith(prefix)
        ]
        matching_instances.sort(key=lambda item: item.get("name", ""))

        instance_names = [
            inst["name"] for inst in matching_instances if inst.get("name")
        ]
        dns_records_set = set()

        # Check DNS records for each instance name
        for inst_name in instance_names:
            try:
                zone_id = dns.zone_id()
                record = dns._first(zone_id, inst_name, "A")
                if record:
                    dns_records_set.add(inst_name)
            except Exception:
                logger.debug(
                    "Could not query DNS record for %s", inst_name, exc_info=True
                )

        sorted_vms = sorted(instance_names)
        sorted_dns = sorted(dns_records_set)

        if dry_run:
            logger.info(
                "Dry run: found %d instance(s), %d DNS record(s)",
                len(sorted_vms),
                len(sorted_dns),
            )
            return DestroyResult(vms=sorted_vms, dns_records=sorted_dns)

        logger.info(
            "Destroying %d instance(s) and associated DNS records",
            len(sorted_vms),
        )

        # 1. Remove DNS records
        for inst_name in sorted_vms:
            try:
                dns.remove_node_records(inst_name)
            except Exception:
                logger.warning("Could not remove DNS records for %s", inst_name)
                logger.debug("DNS removal failure", exc_info=True)

        # 2. Delete instances
        for inst in matching_instances:
            inst_id = str(inst.get("id", ""))
            name = inst.get("name", inst_id)
            try:
                api.delete_instance(inst_id)
            except IbmcApiError as exc:
                if exc.status != 404:
                    raise NodeError(f"Failed to remove {name}.") from exc

        # 3. Wait for instances to disappear
        for inst in matching_instances:
            inst_id = str(inst.get("id", ""))
            name = inst.get("name", inst_id)

            def gone(_attempt: int, _inst_id: str = inst_id) -> bool:
                try:
                    return api.get_instance(_inst_id) is None
                except IbmcApiError:
                    return False

            if not waiter.wait(gone, 600):
                raise NodeError(f"Failed to remove {name}.")

        logger.info("Done destroying IBM Cloud VPC instances")
        return DestroyResult(vms=sorted_vms, dns_records=sorted_dns)

    def discover_nodes(
        self,
        cluster_conf: Dict[str, Any],
        instances_name: Optional[str],
        custom_config: Optional[Dict[str, str]],
        run_id: Optional[str] = None,
    ) -> Tuple[str, Dict[str, IbmcNode]]:
        """Find the instances of one cluster; nothing is changed.

        The instances are named ``<cluster>-<env>-<run id>-node<N>[-<suffix>]``
        (see :func:`~cephforge.providers.common.generate_node_name`).

        Raises:
            ValidationError: On an invalid topology or when the instances of
                several runs exist and ``run_id`` is not given.
            NodeError: When a node of the topology has no instance.
        """
        ceph_cluster = cluster_section(cluster_conf)
        config = self._resolve_config(custom_config)
        keys = node_keys(ceph_cluster)
        if not keys:
            raise ValidationError("The ceph-cluster section defines no nodes.")

        api = self._api or IbmcApi.from_config(config, sleep_fn=self._sleep)
        resolver = ResourceResolver(api, config.vpc_name)
        dns = DnsRecords(
            api, config.dns_zone_name, config.dns_svc_id, sleep_fn=self._sleep
        )
        prefix = self._name_prefix(ceph_cluster, instances_name)

        runs: Dict[str, Dict[str, Any]] = {}
        for inst in self._vpc_instances(api, config, resolver.vpc_id()):
            parsed = parse_node_name(inst.get("name") or "", prefix)
            if parsed:
                runs.setdefault(parsed[0], {})[parsed[1]] = inst
        found_run, found = pick_run_nodes(runs, keys, run_id)

        cluster_node_map = cluster_nodes(ceph_cluster)
        nodes: Dict[str, IbmcNode] = {}
        for key in keys:
            node_dict = cluster_node_map.get(key) or {}
            node = IbmcNode(
                config,
                api,
                resolver=resolver,
                dns=dns,
                waiter=self._waiter,
                node_id=str(node_dict.get("id") or key),
                roles=RolesContainer(node_dict.get("role")),
                resolve_hostname=self._resolve_hostname,
            )
            node.node = found[key]
            nodes[key] = node
        logger.info("Found %d IBM Cloud node(s) of run %s", len(nodes), found_run)
        return found_run, nodes

    @staticmethod
    def _name_prefix(
        ceph_cluster: Mapping[str, Any], instances_name: Optional[str]
    ) -> str:
        """Return ``<cluster>-[<env>-]`` as the instance names start (sanitized)."""
        cluster_name = sanitize_hostname_part(ceph_cluster.get("name") or "ceph")
        if instances_name:
            return f"{cluster_name}-{sanitize_hostname_part(instances_name)}-"
        return f"{cluster_name}-"

    @staticmethod
    def _vpc_instances(
        api: IbmcApi, config: IbmcConfig, vpc_id: str
    ) -> List[Dict[str, Any]]:
        """Return the instances of the VPC."""
        return [
            inst
            for inst in api.list_instances(vpc_id=vpc_id)
            if not inst.get("vpc")
            or inst.get("vpc", {}).get("id") == vpc_id
            or inst.get("vpc", {}).get("name") == config.vpc_name
        ]

    @staticmethod
    def _preflight(specs: Any, resolver: ResourceResolver, dns: DnsRecords) -> None:
        """Resolve every named resource (cached) and check subnet zones.

        Raises:
            ValidationError: If a resource does not exist or a subnet is not
                in the zone of the node.
        """
        resolver.vpc_id()
        dns.zone_id()
        for spec in specs:
            subnet = resolver.subnet(spec.subnet_name)
            subnet_zone = (subnet.get("zone") or {}).get("name")
            if subnet_zone and subnet_zone != spec.zone:
                raise ValidationError(
                    f"Subnet {spec.subnet_name} belongs to zone {subnet_zone} "
                    f"but {spec.node_key} is placed in {spec.zone}."
                )
            resolver.security_group_id(spec.security_group)
            resolver.key_id(spec.key_name)
            resolver.image_id(spec.image_name)

    def _setup_node(
        self,
        spec: NodeSpec,
        config: IbmcConfig,
        api: IbmcApi,
        resolver: ResourceResolver,
        dns: DnsRecords,
    ) -> IbmcNode:
        """Create one instance; wrapped by the retry decorator.

        A failure removes the instance, volumes and DNS records this attempt
        created before the error propagates (to the retry for soft errors).
        """
        node = IbmcNode(
            config,
            api,
            resolver=resolver,
            dns=dns,
            waiter=self._waiter,
            node_id=spec.node_id,
            roles=spec.roles,
            resolve_hostname=self._resolve_hostname,
        )
        try:
            node.create(
                spec.node_name,
                spec.image_name,
                spec.profile,
                spec.subnet_name,
                spec.zone,
                spec.key_name,
                spec.security_group,
                user_data=spec.cloud_data,
                no_of_volumes=spec.no_of_volumes,
                disk_size=spec.disk_size,
            )
        except Exception as exc:
            # Soft errors are retried; any other error ends the run, but what
            # this attempt created is removed in both cases.
            logger.warning(
                "Creating %s failed (%s); cleaning up what it created",
                spec.node_key,
                type(exc).__name__,
            )
            logger.debug("Create failure detail", exc_info=True)
            self._discard(node, spec)
            raise
        return node

    @staticmethod
    def _discard(node: IbmcNode, spec: NodeSpec) -> None:
        """Remove what the failed attempt created (never anything else)."""
        try:
            node.cleanup()
        except Exception:
            logger.warning(
                "Cleanup of %s failed; details at debug level", spec.node_key
            )
            logger.debug("Cleanup failure detail", exc_info=True)


__all__: Tuple[str, ...] = ("IbmcProvider", "SSH_USERNAME")
