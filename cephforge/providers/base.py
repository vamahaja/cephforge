"""CloudProvider abstract base class, VMNode contract and SSHSettings.

:class:`VMNode` is the minimum contract any provider VM object must satisfy so
the provisioner can build :class:`~cephforge.core.models.ClusterNode` objects
without caring which cloud it is on.

:class:`CloudProvider` is the ABC every cloud provider subclasses.

:class:`SSHSettings` is a small dataclass that providers return from
:meth:`CloudProvider.ssh_settings`; the provisioner uses it, together with the
CLI ``--ssh-private-key`` override, to build ``ClusterNode`` objects.

:func:`to_cluster_nodes` is a concrete helper that assembles ``ClusterNode``
objects from a dict of ``VMNode`` objects and the per-cloud ``SSHSettings``.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

from cephforge.core.exceptions import NodeError, ProviderError
from cephforge.core.logger import get_logger
from cephforge.core.models import ClusterNode, RolesContainer

logger = get_logger("providers.base")

# Role that marks Windows iSCSI-client nodes; they are skipped because they
# cannot be SSH-connected by the provisioner.
WIN_ISCSI_ROLE = "win-iscsi-clients"

# Default wait (seconds) between VM creation and first SSH attempt.
# Providers that need a longer warm-up should set post_create_wait_seconds on
# their class (e.g. 75 for OneCloud).
DEFAULT_POST_CREATE_WAIT = 15


class VMNode:
    """Structural contract for provider VM objects.

    Provider-specific VM classes (``OcpVirtNode``, ``IbmcNode``, …) must
    expose at least these attributes. Attribute access is used directly by
    :func:`to_cluster_nodes`; no formal interface enforcement is done here so
    provider classes can remain plain or @dataclass, as preferred.

    Required attributes
    -------------------
    ip_address : str
        Primary IPv4 address of the VM.
    hostname : str
        Hostname (or VM name) as reported by the cloud.
    subnet : str
        IPv4 network CIDR of the node.
    role : RolesContainer
        Roles assigned to the node (from cluster conf).
    no_of_volumes : int
        Number of data volumes attached (beyond the boot disk).
    id : str
        Node id from the cluster conf (e.g. ``node1``).

    Optional attributes
    -------------------
    ipv6_address : str | None
    ipv6_subnet : str | None
    vmname : str | None
        VM name as displayed in the cloud console.  When absent, ``hostname``
        is used.

    Methods
    -------
    delete()
        Best-effort teardown.  Providers call this in their retry/cleanup
        handlers; it should not raise on a double-delete.
    """

    # Required writable attributes and read-only properties documented for
    # subclasses. Read-only properties allow provider nodes to implement them
    # with ``@property`` without violating attribute mutability checks.
    role: RolesContainer
    id: str
    ipv6_address: Optional[str]
    ipv6_subnet: Optional[str]

    @property
    def ip_address(self) -> str:  # pragma: no cover
        """Primary IPv4 address of the VM."""
        raise NotImplementedError

    @property
    def hostname(self) -> str:  # pragma: no cover
        """Hostname (or VM name) as reported by the cloud."""
        raise NotImplementedError

    @property
    def subnet(self) -> str:  # pragma: no cover
        """IPv4 network CIDR of the node."""
        raise NotImplementedError

    @property
    def no_of_volumes(self) -> int:  # pragma: no cover
        """Number of data volumes attached (beyond the boot disk)."""
        raise NotImplementedError

    @property
    def vmname(self) -> Optional[str]:  # pragma: no cover
        """VM name as displayed in the cloud console."""
        raise NotImplementedError

    def delete(self) -> None:  # pragma: no cover
        """Tear down the VM (best-effort)."""
        raise NotImplementedError


@dataclass
class SSHSettings:
    """SSH credentials a provider returns for each VM.

    Fields
    ------
    username : str
        Non-root SSH user (e.g. ``cephuser``).
    root_username : str
        User with root rights (default ``root``).
    private_key_path : str
        Path to the private key used to log in.
    private_key_password : str
        Passphrase for the private key (empty string when unprotected).
    bootstrap_key_path : str
        Path to a one-time bootstrap key (OneCloud only; empty otherwise).
    bootstrap_key_password : str
        Passphrase for the bootstrap key (empty string when unused).
    """

    username: str
    root_username: str = "root"
    private_key_path: str = ""
    private_key_password: str = field(default="", repr=False)
    bootstrap_key_path: str = ""
    bootstrap_key_password: str = field(default="", repr=False)


@dataclass
class DestroyResult:
    """Resources discovered or destroyed by :meth:`CloudProvider.destroy_nodes`.

    Fields
    ------
    vms : List[str]
        Names of VMs or virtual server instances.
    volumes : List[str]
        Names of data volumes or PVCs.
    dns_records : List[str]
        Names of DNS records removed.
    secrets : List[str]
        Names of secrets removed.
    """

    vms: List[str] = field(default_factory=list)
    volumes: List[str] = field(default_factory=list)
    dns_records: List[str] = field(default_factory=list)
    secrets: List[str] = field(default_factory=list)


class CloudProvider(ABC):
    """Abstract base class for all cloud providers.

    Concrete subclasses implement the providers (for example ``OcpVirtProvider``,
    ``IbmcProvider`` and ``OnecloudProvider``).

    Class attributes
    ----------------
    name : str
        Provider name as used by ``--provider`` (e.g. ``"ibmc"``, ``"ocpvirt"``).
    post_create_wait_seconds : int
        Seconds to wait after VM creation before attempting SSH.
        Defaults to :data:`DEFAULT_POST_CREATE_WAIT` (15 s).
    """

    name: str
    post_create_wait_seconds: int = DEFAULT_POST_CREATE_WAIT

    @abstractmethod
    def validate_credentials(self) -> None:
        """Raise :class:`~cephforge.core.exceptions.ValidationError` on bad creds.

        Called before any VMs are created so the user gets an early failure
        with a clear message rather than a mid-run crash.
        """

    @abstractmethod
    def create_nodes(
        self,
        cluster_conf: Dict[str, Any],
        vm_conf: Dict[str, Any],
        run_id: str,
        instances_name: Optional[str],
        custom_config: Optional[Dict[str, str]],
    ) -> Dict[str, Any]:
        """Create all VMs for one cluster and return a node-key → VMNode dict.

        Args:
            cluster_conf: The ``ceph-cluster`` mapping from the cluster conf.
            vm_conf: The loaded VM configuration mapping.
            run_id: Unique run id (e.g. ``"20DBDH"``).
            instances_name: Optional ``--env`` prefix.
            custom_config: Parsed ``--custom-config`` values.

        Returns:
            Mapping of node-key (e.g. ``"node1"``) to a :class:`VMNode`.
        """

    @abstractmethod
    def destroy_nodes(
        self,
        cluster_conf: Dict[str, Any],
        instances_name: Optional[str],
        custom_config: Optional[Dict[str, str]],
        dry_run: bool = False,
    ) -> DestroyResult:
        """Destroy all VMs and resources for one cluster.

        Args:
            cluster_conf: The ``ceph-cluster`` mapping from the cluster topology.
            instances_name: Optional ``--env`` prefix.
            custom_config: Parsed ``--custom-config`` values.
            dry_run: When True, discover and return resources without deleting.

        Returns:
            :class:`DestroyResult` of discovered or destroyed resources.
        """

    def discover_nodes(
        self,
        cluster_conf: Dict[str, Any],
        instances_name: Optional[str],
        custom_config: Optional[Dict[str, str]],
        run_id: Optional[str] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        """Find the existing systems of one cluster; nothing is created or changed.

        Args:
            cluster_conf: The ``ceph-cluster`` mapping from the cluster topology.
            instances_name: Optional ``--env`` prefix.
            custom_config: Parsed ``--custom-config`` values.
            run_id: Run id of the systems to find. May be omitted when only the
                systems of one run exist.

        Returns:
            ``(run id, {node key: VMNode})`` with one entry per node of the
            topology.

        Raises:
            ValidationError: When the systems of several runs exist and no run
                id was given.
            NodeError: When no system, or not every node of the topology, was
                found.
            ProviderError: When the provider cannot discover systems.
        """
        raise ProviderError(f"The {self.name} provider cannot discover systems.")

    @abstractmethod
    def ssh_settings(self, vm_node: Any) -> SSHSettings:
        """Return SSH credentials for *vm_node*.

        The provisioner calls this once per VM to build
        :class:`~cephforge.core.models.ClusterNode` objects generically.
        """


def to_cluster_nodes(
    vms: Dict[str, Any],
    ssh_settings_fn,
    *,
    use_ipv6: bool = False,
    ssh_private_key_override: Optional[str] = None,
    strict_host_key_checking: bool = False,
    extra_roles: Optional[Dict[str, Iterable[str]]] = None,
) -> Dict[str, ClusterNode]:
    """Build :class:`~cephforge.core.models.ClusterNode` objects from a VM dict.

    Args:
        vms: Mapping of node-key → :class:`VMNode` (as returned by
            :meth:`CloudProvider.create_nodes`).
        ssh_settings_fn: Callable ``(vm_node) -> SSHSettings``.  Pass
            ``provider.ssh_settings`` directly.
        use_ipv6: Passed to each :class:`~cephforge.core.models.ClusterNode`.
        ssh_private_key_override: When set, replaces the provider's
            ``private_key_path`` for every node (honours ``--ssh-private-key``).
        strict_host_key_checking: Forwarded to SSH connections.
        extra_roles: Optional mapping of node-key → additional roles.

    Returns:
        Mapping of node-key → :class:`~cephforge.core.models.ClusterNode`.
        Nodes whose role is *only* :data:`WIN_ISCSI_ROLE` are skipped with a
        logged warning (Windows iSCSI clients cannot be SSH-connected).

    Raises:
        :class:`~cephforge.core.exceptions.NodeError`: If any VM is missing a
            required attribute.
    """
    nodes: Dict[str, ClusterNode] = {}
    for node_key, vm in vms.items():
        try:
            role = getattr(vm, "role", None)
            if role is None:
                role = RolesContainer()
            elif not isinstance(role, RolesContainer):
                role = RolesContainer(role)
        except Exception as exc:
            raise NodeError(
                f"Node {node_key!r}: cannot read role attribute: {exc}"
            ) from exc

        # Skip Windows iSCSI-client nodes; they cannot be SSH-connected.
        role_list = role.to_list(exclude_pool=True)
        if role_list == [WIN_ISCSI_ROLE]:
            logger.warning(
                "Node %r has role '%s' and will be skipped "
                "(Windows iSCSI clients are not supported).",
                node_key,
                WIN_ISCSI_ROLE,
            )
            continue

        try:
            settings = ssh_settings_fn(vm)
        except Exception as exc:
            raise NodeError(f"Node {node_key!r}: ssh_settings() raised: {exc}") from exc

        key_path = ssh_private_key_override or settings.private_key_path

        if extra_roles:
            for r in extra_roles.get(node_key, []):
                role.append(r)

        node = ClusterNode(
            id=getattr(vm, "id", node_key),
            hostname=getattr(vm, "hostname", ""),
            ipv4_address=getattr(vm, "ip_address", ""),
            username=settings.username,
            ipv4_subnet=getattr(vm, "subnet", None) or None,
            ipv6_address=getattr(vm, "ipv6_address", None),
            ipv6_subnet=getattr(vm, "ipv6_subnet", None),
            use_ipv6=use_ipv6,
            roles=role,
            no_of_volumes=getattr(vm, "no_of_volumes", 0),
            root_username=settings.root_username,
            private_key_path=key_path,
            private_key_password=settings.private_key_password,
            bootstrap_key_path=settings.bootstrap_key_path,
            bootstrap_key_password=settings.bootstrap_key_password,
            vm_node=vm,
            strict_host_key_checking=strict_host_key_checking,
        )
        nodes[node_key] = node
    return nodes
