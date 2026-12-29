"""Data models of a provisioned cluster: roles, nodes and the cluster itself.

These classes hold only what the provisioning phase needs (addresses, roles,
expected volumes, SSH settings and a handle to the provider VM object). SSH
access is delegated to :mod:`cephforge.core.ssh`.
"""

import os
from typing import Any, Iterable, Iterator, List, Optional, Tuple, Union

from cephforge.core.exceptions import NodeError, SSHError, ValidationError
from cephforge.core.ssh import SSHConnection, read_data_disks

POOL_ROLE = "pool"
DEFAULT_ROOT_USERNAME = "root"


class RolesContainer:
    """Ordered list of unique role names of a node.

    A node without any role carries the single placeholder role ``pool``;
    the placeholder is dropped as soon as real roles are added
    through :meth:`update_role`. Comparing the container with a string using
    ``==`` checks whether that role is present, like the ``in`` operator;
    comparing it with another container or an iterable of roles compares the
    sets of roles.
    """

    def __init__(self, roles: Union[str, Iterable[str], None] = None) -> None:
        """Create the container.

        Args:
            roles: A role name, an iterable of role names or None.

        Raises:
            ValidationError: If a role is not a non-empty string.
        """
        self._roles: List[str] = []
        if isinstance(roles, str):
            roles = [roles]
        self.extend(roles or [])
        if not self._roles:
            self._roles.append(POOL_ROLE)

    @staticmethod
    def _check(role: Any) -> str:
        """Return the stripped role or raise if it is not a usable name."""
        if not isinstance(role, str) or not role.strip():
            raise ValidationError("A node role must be a non-empty string")
        return role.strip()

    def append(self, role: str) -> None:
        """Add a role unless it is already present."""
        role = self._check(role)
        if role not in self._roles:
            self._roles.append(role)

    def extend(self, roles: Iterable[str]) -> None:
        """Add several roles, keeping the first-seen order."""
        for role in roles:
            self.append(role)

    def remove(self, role: str) -> None:
        """Remove a role; raises ValueError when it is not present."""
        self._roles.remove(role)

    def update_role(self, roles: Iterable[str]) -> None:
        """Add roles and drop the ``pool`` placeholder."""
        if POOL_ROLE in self._roles:
            self._roles.remove(POOL_ROLE)
        self.extend(roles)

    def clear(self) -> None:
        """Reset to the ``pool`` placeholder."""
        self._roles = [POOL_ROLE]

    def to_list(self, exclude_pool: bool = False) -> List[str]:
        """Return a copy of the roles, optionally without ``pool``."""
        if exclude_pool:
            return [role for role in self._roles if role != POOL_ROLE]
        return list(self._roles)

    def __contains__(self, role: object) -> bool:
        return role in self._roles

    def __iter__(self) -> Iterator[str]:
        return iter(self._roles)

    def __len__(self) -> int:
        return len(self._roles)

    def __getitem__(self, key):
        return self._roles[key]

    def __eq__(self, other: object) -> bool:
        if isinstance(other, str):
            return other in self._roles
        if isinstance(other, RolesContainer):
            return set(self._roles) == set(other._roles)
        if isinstance(other, (list, tuple, set, frozenset)):
            return set(self._roles) == set(other)
        return NotImplemented

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return f"RolesContainer({self._roles!r})"


class ClusterNode:
    """A cluster node: addresses, roles, SSH settings and VM handle.

    Providers build one instance per created VM. The address used for SSH
    (:attr:`ip_address`) and the network of the node (:attr:`subnet`) are the
    IPv6 ones when ``use_ipv6`` is set and an IPv6 address is known, the IPv4
    ones otherwise. Secrets (key passwords) are never part of ``repr``.
    """

    def __init__(
        self,
        id: str,
        hostname: str,
        ipv4_address: str,
        username: str,
        *,
        ipv4_subnet: Optional[str] = None,
        ipv6_address: Optional[str] = None,
        ipv6_subnet: Optional[str] = None,
        use_ipv6: bool = False,
        roles: Union[str, Iterable[str], RolesContainer, None] = None,
        no_of_volumes: int = 0,
        root_username: Optional[str] = None,
        private_key_path: Optional[str] = None,
        private_key_password: Optional[str] = None,
        bootstrap_key_path: Optional[str] = None,
        bootstrap_key_password: Optional[str] = None,
        vm_node: Any = None,
        strict_host_key_checking: bool = False,
    ) -> None:
        """Create a node.

        Args:
            id: Node id from the cluster conf (for example ``node1``).
            hostname: Hostname (or VM name) reported by the provider.
            ipv4_address: IPv4 address of the node.
            username: Non-root SSH user (for example ``cephuser``).
            ipv4_subnet: IPv4 network (CIDR) of the node.
            ipv6_address: IPv6 address, when the cloud assigned one.
            ipv6_subnet: IPv6 network (CIDR).
            use_ipv6: Prefer the IPv6 address and subnet when available.
            roles: Role name(s) of the node.
            no_of_volumes: Number of data volumes the node should have.
            root_username: SSH user with root rights (default ``root``).
            private_key_path: Private key used to log in (``~`` is expanded).
            private_key_password: Passphrase of the private key, if any.
            bootstrap_key_path: Key used for the first login (onecloud).
            bootstrap_key_password: Passphrase of the bootstrap key, if any.
            vm_node: Provider VM object the node was created from.
            strict_host_key_checking: Only trust hosts from known_hosts.

        Raises:
            ValidationError: If a mandatory value is missing or invalid.
        """
        for label, value in (
            ("id", id),
            ("hostname", hostname),
            ("ip address", ipv4_address),
            ("username", username),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValidationError(f"Node {label} must be a non-empty string")
        if (
            isinstance(no_of_volumes, bool)
            or not isinstance(no_of_volumes, int)
            or no_of_volumes < 0
        ):
            raise ValidationError("Node volume count must be a non-negative integer")

        self.id = id
        self.vmname = hostname
        self.hostname = hostname
        self.username = username
        self.root_username = root_username or DEFAULT_ROOT_USERNAME
        self.ipv4_address = ipv4_address
        self.ipv4_subnet = ipv4_subnet
        self.ipv6_address = ipv6_address
        self.ipv6_subnet = ipv6_subnet
        self.use_ipv6 = bool(use_ipv6)
        self.roles = (
            roles if isinstance(roles, RolesContainer) else RolesContainer(roles)
        )
        self.no_of_volumes = no_of_volumes
        self.private_key_path = _expand(private_key_path)
        self.private_key_password = private_key_password
        self.bootstrap_key_path = _expand(bootstrap_key_path)
        self.bootstrap_key_password = bootstrap_key_password
        self.vm_node = vm_node
        self.strict_host_key_checking = strict_host_key_checking
        self._connection: Optional[SSHConnection] = None
        self._root_connection: Optional[SSHConnection] = None

    @property
    def ip_address(self) -> str:
        """Active address: IPv6 when ``use_ipv6`` and set, else IPv4."""
        if self.use_ipv6 and self.ipv6_address:
            return self.ipv6_address
        return self.ipv4_address

    @property
    def subnet(self) -> Optional[str]:
        """Active subnet: IPv6 when ``use_ipv6`` and set, else IPv4."""
        if self.use_ipv6 and self.ipv6_subnet:
            return self.ipv6_subnet
        return self.ipv4_subnet

    @property
    def vmshortname(self) -> str:
        """VM name up to the first dot."""
        return self.vmname.split(".")[0]

    @property
    def shortname(self) -> str:
        """Hostname up to the first dot."""
        return self.hostname.split(".")[0]

    @property
    def expected_volumes(self) -> int:
        """Number of data volumes the node should have."""
        return self.no_of_volumes

    def _new_connection(self, username: str) -> SSHConnection:
        """Create an (unconnected) SSH connection for a user of this node."""
        return SSHConnection(
            self.ip_address,
            username,
            private_key_path=self.private_key_path,
            private_key_password=self.private_key_password,
            strict_host_key_checking=self.strict_host_key_checking,
        )

    @property
    def connection(self) -> SSHConnection:
        """SSH connection as the non-root user (created on first use)."""
        if self._connection is None:
            self._connection = self._new_connection(self.username)
        return self._connection

    @property
    def root_connection(self) -> SSHConnection:
        """SSH connection as the root user (created on first use)."""
        if self._root_connection is None:
            self._root_connection = self._new_connection(self.root_username)
        return self._root_connection

    def connect(self, root: bool = False) -> None:
        """Open the SSH connection(s) of the node.

        Args:
            root: Also open the connection of the root user.

        Raises:
            SSHError: If a connection cannot be established.
        """
        self.connection.connect()
        if root:
            self.root_connection.connect()

    def exec_command(
        self,
        cmd: str,
        timeout: float = 600,
        check_ec: bool = True,
        as_root: bool = False,
        stdin: Optional[str] = None,
    ) -> Tuple[str, str, int]:
        """Run a command on the node.

        ``stdin`` is sent to the standard input of the command; use it instead
        of the command line for secrets and file contents.

        Returns:
            (stdout, stderr, exit status).

        Raises:
            SSHError: If the command cannot be run, times out, or returns a
                non-zero exit status while ``check_ec`` is set.
        """
        conn = self.root_connection if as_root else self.connection
        if stdin is None:
            out, err, status = conn.exec_command(cmd, timeout=timeout)
        else:
            out, err, status = conn.exec_command(cmd, timeout=timeout, stdin=stdin)
        if check_ec and status != 0:
            raise SSHError(
                f"Command failed with exit status {status} on node {self.id} "
                f"({self.vmname}, {self.ip_address})"
            )
        return out, err, status

    def get_data_disks(self) -> List[str]:
        """Return the device paths of the data disks (boot disk excluded)."""
        return read_data_disks(self)

    def close(self) -> None:
        """Close every SSH connection of the node."""
        for conn in (self._connection, self._root_connection):
            if conn is not None:
                conn.close()

    def __repr__(self) -> str:
        return (
            f"ClusterNode(id={self.id!r}, hostname={self.hostname!r}, "
            f"ip_address={self.ip_address!r}, roles={self.roles.to_list()!r})"
        )


def _expand(path: Optional[str]) -> str:
    """Return a stripped path with ``~`` expanded, or '' when unset."""
    if not path:
        return ""
    return os.path.expanduser(str(path).strip())


class Cluster:
    """A named set of nodes."""

    def __init__(
        self,
        name: str,
        nodes: Optional[Iterable[ClusterNode]] = None,
        use_ipv6: bool = False,
    ) -> None:
        """Create a cluster.

        Raises:
            ValidationError: If the name is empty or node ids are duplicated.
        """
        if not isinstance(name, str) or not name.strip():
            raise ValidationError("Cluster name must be a non-empty string")
        self.name = name
        self.use_ipv6 = bool(use_ipv6)
        self.nodes: List[ClusterNode] = []
        for node in nodes or []:
            self.add_node(node)

    def add_node(self, node: ClusterNode) -> None:
        """Add a node.

        Raises:
            ValidationError: If a node with the same id exists already.
        """
        if any(existing.id == node.id for existing in self.nodes):
            raise ValidationError(f"Duplicate node id {node.id!r} in cluster")
        self.nodes.append(node)

    def get_node_by_id(self, node_id: str) -> ClusterNode:
        """Return the node with the given id.

        Raises:
            NodeError: If there is no such node.
        """
        for node in self.nodes:
            if node.id == node_id:
                return node
        raise NodeError(f"Node {node_id!r} not found in cluster {self.name!r}")

    def close(self) -> None:
        """Close the SSH connections of all nodes."""
        for node in self.nodes:
            node.close()

    def __iter__(self) -> Iterator[ClusterNode]:
        return iter(self.nodes)

    def __len__(self) -> int:
        return len(self.nodes)

    def __repr__(self) -> str:
        return f"Cluster(name={self.name!r}, nodes={len(self.nodes)})"
