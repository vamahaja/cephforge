"""SSH access to cluster nodes.

Provides :class:`SSHConnection` (paramiko, key based authentication only),
:func:`run_on_nodes` to run a function on many nodes concurrently and
:func:`read_data_disks` to list the data disks of a node.

Host key policy: by default the host keys of new systems are accepted
automatically (freshly created VMs are not in any ``known_hosts``) and a note
is logged once per process. With ``strict_host_key_checking`` only hosts that
are present in the user's or the system ``known_hosts`` are accepted.

Passwords, passphrases and key contents are never logged or put in an
exception message; details are logged at debug level (the package log filter
additionally masks secret-like values).
"""

import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Iterable, List, Optional, Tuple

import paramiko

from cephforge.core.exceptions import (
    CephForgeError,
    NodeError,
    SSHError,
    ValidationError,
)
from cephforge.core.logger import get_logger

log = get_logger("ssh")

CONCURRENCY_ENV_VAR = "CEPHFORGE_CONNECT_CONCURRENCY"
DEFAULT_CONCURRENCY = 32
DEFAULT_CONNECT_TIMEOUT = 30
DEFAULT_MAX_ATTEMPTS = 20
DEFAULT_INITIAL_DELAY = 2.0
DEFAULT_MAX_DELAY = 15.0
DEFAULT_COMMAND_TIMEOUT = 600
SYSTEM_KNOWN_HOSTS = "/etc/ssh/ssh_known_hosts"
PROGRESS_INTERVAL = 10

_HOST_KEY_NOTE_LOCK = threading.Lock()
_host_key_note_logged = False
_READ_CHUNK = 65536
_POLL_INTERVAL = 0.05

# Commands used to list the data disks; nothing is interpolated into them.
_BOOT_DISK_CMD = "findmnt -v -n -T / -o SOURCE"
_DISKS_CMD = "lsblk -np -r -o name,type | grep disk"
_DEVICE_RE = re.compile(r"^/dev/[A-Za-z0-9._/+:-]+$")
# Partition names that end in "p<N>" (nvme0n1p2, mmcblk0p1, loop0p1).
_P_PARTITION_RE = re.compile(r"^(/dev/(?:nvme\d+n\d+|mmcblk\d+|loop\d+))(?:p\d+)?$")
# Partition names that end in plain digits (sda3, vda1, xvda2, hda1).
_PLAIN_PARTITION_RE = re.compile(r"^(/dev/(?:sd|vd|xvd|hd)[a-z]+)\d*$")


def _note_auto_accept_host_keys() -> None:
    """Log (once per process) that unknown host keys are accepted."""
    global _host_key_note_logged
    with _HOST_KEY_NOTE_LOCK:
        if _host_key_note_logged:
            return
        _host_key_note_logged = True
    log.warning(
        "SSH host keys of new systems are accepted automatically; use "
        "--strict-host-key-checking to only trust hosts in known_hosts"
    )


class SSHConnection:
    """Key based SSH connection to one host.

    The connection is opened by :meth:`connect` (also called implicitly by
    :meth:`exec_command` when it is not active) and closed by :meth:`close`.
    It can be used as a context manager.
    """

    def __init__(
        self,
        host: str,
        username: str,
        *,
        private_key_path: Optional[str] = None,
        private_key_password: Optional[str] = None,
        strict_host_key_checking: bool = False,
        port: int = 22,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        initial_delay: float = DEFAULT_INITIAL_DELAY,
        max_delay: float = DEFAULT_MAX_DELAY,
    ) -> None:
        """Create the (not yet connected) connection.

        Args:
            host: Host name or IP address (IPv4 or IPv6).
            username: Login user.
            private_key_path: RSA, ECDSA or Ed25519 private key file. When
                empty, the default keys of the runner (``~/.ssh/id_*``) are
                tried.
            private_key_password: Passphrase of the private key, if any.
            strict_host_key_checking: Only accept hosts from known_hosts.
            port: SSH port.
            connect_timeout: Timeout of one connection attempt in seconds.
            max_attempts: Number of connection attempts (at least 1).
            initial_delay: Delay before the second attempt; doubled after
                every failed attempt up to ``max_delay`` (seconds).
            max_delay: Upper bound of the retry delay in seconds.

        Raises:
            ValidationError: If a value is invalid.
        """
        if not isinstance(host, str) or not host.strip():
            raise ValidationError("SSH host must be a non-empty string")
        if not isinstance(username, str) or not username.strip():
            raise ValidationError("SSH username must be a non-empty string")
        if connect_timeout <= 0:
            raise ValidationError("SSH connect timeout must be positive")
        if max_attempts < 1:
            raise ValidationError("SSH max attempts must be at least 1")
        if initial_delay < 0 or max_delay < 0:
            raise ValidationError("SSH retry delays must not be negative")
        self.host = host
        self.username = username
        self.port = port
        self.private_key_path = os.path.expanduser(private_key_path or "")
        self._private_key_password = private_key_password or None
        self.strict_host_key_checking = strict_host_key_checking
        self.connect_timeout = connect_timeout
        self.max_attempts = max_attempts
        self.initial_delay = initial_delay
        self.max_delay = max_delay
        self._client: Optional[paramiko.SSHClient] = None

    def __repr__(self) -> str:
        return f"SSHConnection(host={self.host!r}, username={self.username!r})"

    @property
    def is_active(self) -> bool:
        """True when the connection is open."""
        if self._client is None:
            return False
        transport = self._client.get_transport()
        return bool(transport and transport.is_active())

    def _load_key(self) -> Optional[paramiko.PKey]:
        """Load the private key (RSA, ECDSA or Ed25519), if one is set."""
        if not self.private_key_path:
            return None
        password = (
            self._private_key_password.encode("utf-8")
            if self._private_key_password
            else None
        )
        try:
            return paramiko.PKey.from_path(self.private_key_path, password)
        except Exception as exc:
            log.debug("Unable to load the SSH private key: %s", type(exc).__name__)
            raise SSHError(
                "Unable to load the SSH private key (check the path, the key "
                "type and the passphrase)"
            ) from exc

    def _build_client(self) -> paramiko.SSHClient:
        """Create an SSH client with the configured host-key policy."""
        client = paramiko.SSHClient()
        if self.strict_host_key_checking:
            client.load_system_host_keys()
            try:
                client.load_system_host_keys(SYSTEM_KNOWN_HOSTS)
            except OSError:
                pass
            client.set_missing_host_key_policy(paramiko.RejectPolicy())
        else:
            _note_auto_accept_host_keys()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())  # noqa: S507
        return client

    def connect(self) -> None:
        """Open the connection, retrying with exponential backoff.

        Raises:
            SSHError: If the key cannot be loaded or no attempt succeeded.
        """
        if self.is_active:
            return
        self.close()
        pkey = self._load_key()
        delay = self.initial_delay
        for attempt in range(1, self.max_attempts + 1):
            client = self._build_client()
            try:
                log.debug(
                    "SSH connect attempt %d/%d to %s as %s",
                    attempt,
                    self.max_attempts,
                    self.host,
                    self.username,
                )
                client.connect(
                    hostname=self.host,
                    port=self.port,
                    username=self.username,
                    pkey=pkey,
                    allow_agent=False,
                    look_for_keys=pkey is None,
                    timeout=self.connect_timeout,
                    banner_timeout=self.connect_timeout,
                    auth_timeout=self.connect_timeout,
                )
            except Exception as exc:
                client.close()
                log.debug(
                    "SSH connect to %s as %s failed: %s: %s",
                    self.host,
                    self.username,
                    type(exc).__name__,
                    exc,
                )
                if self._is_fatal(exc):
                    raise SSHError(
                        f"Unable to connect to {self.host}: host key rejected"
                    ) from exc
                if attempt == self.max_attempts:
                    raise SSHError(
                        f"Unable to connect to {self.host} as {self.username} "
                        f"after {attempt} attempt(s)"
                    ) from exc
                log.info(
                    "SSH connect to %s failed (attempt %d/%d), retrying in %.0fs",
                    self.host,
                    attempt,
                    self.max_attempts,
                    delay,
                )
                time.sleep(delay)
                delay = min(max(delay, 0.5) * 2, self.max_delay)
            else:
                self._client = client
                log.info("SSH connected to %s as %s", self.host, self.username)
                return

    @staticmethod
    def _is_fatal(exc: BaseException) -> bool:
        """True for errors that a retry cannot fix (rejected host key)."""
        if isinstance(exc, paramiko.BadHostKeyException):
            return True
        return isinstance(exc, paramiko.SSHException) and "known_hosts" in str(exc)

    def exec_command(
        self,
        cmd: str,
        timeout: float = DEFAULT_COMMAND_TIMEOUT,
        stdin: Optional[str] = None,
    ) -> Tuple[str, str, int]:
        """Run a command and wait for it to finish.

        The command is passed to the remote shell as is, so the caller must
        make sure that it contains no untrusted input. Connects first when the
        connection is not active.

        Args:
            cmd: Command line.
            timeout: Maximum run time in seconds.
            stdin: Text sent to the standard input of the command. Use it for
                secrets and file contents: unlike the command line, the input
                does not show up in the process list of the node.

        Returns:
            (stdout, stderr, exit status).

        Raises:
            SSHError: If the command cannot be started, or does not finish
                within ``timeout`` seconds.
        """
        if not isinstance(cmd, str) or not cmd.strip():
            raise ValidationError("Command must be a non-empty string")
        if timeout <= 0:
            raise ValidationError("Command timeout must be positive")
        self.connect()
        channel = None
        try:
            assert self._client is not None  # noqa: S101 - guaranteed by connect()
            transport = self._client.get_transport()
            channel = transport.open_session(timeout=self.connect_timeout)
            channel.exec_command(cmd)
            if stdin is not None:
                channel.sendall(stdin.encode("utf-8"))
                channel.shutdown_write()
            out, err = self._collect(channel, time.monotonic() + timeout)
            status = channel.recv_exit_status()
            out += self._drain(channel, stderr=False)
            err += self._drain(channel, stderr=True)
        except SSHError:
            raise
        except Exception as exc:
            log.debug(
                "SSH command on %s failed: %s: %s",
                self.host,
                type(exc).__name__,
                exc,
            )
            raise SSHError(f"Unable to run a command on {self.host}") from exc
        finally:
            if channel is not None:
                try:
                    channel.close()
                except Exception:  # noqa: S110 - best effort cleanup
                    pass
        log.debug("SSH command on %s exited with status %d", self.host, status)
        return (
            out.decode("utf-8", errors="replace"),
            err.decode("utf-8", errors="replace"),
            status,
        )

    def _collect(self, channel: Any, deadline: float) -> Tuple[bytes, bytes]:
        """Read stdout and stderr until the command exits or time runs out."""
        out = b""
        err = b""
        while not channel.exit_status_ready():
            out += self._drain(channel, stderr=False)
            err += self._drain(channel, stderr=True)
            if time.monotonic() >= deadline:
                log.debug("SSH command on %s timed out", self.host)
                raise SSHError(f"Command timed out on {self.host}")
            time.sleep(_POLL_INTERVAL)
        return out, err

    @staticmethod
    def _drain(channel: Any, stderr: bool) -> bytes:
        """Return everything that is currently buffered on a stream."""
        ready = channel.recv_stderr_ready if stderr else channel.recv_ready
        recv = channel.recv_stderr if stderr else channel.recv
        data = b""
        while ready():
            chunk = recv(_READ_CHUNK)
            if not chunk:
                break
            data += chunk
        return data

    def close(self) -> None:
        """Close the connection; safe to call repeatedly."""
        client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception as exc:
                log.debug("Closing the SSH connection failed: %s", type(exc).__name__)

    def __enter__(self) -> "SSHConnection":
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def _concurrency(max_workers: Optional[int]) -> int:
    """Return the validated worker count (argument, env var or default)."""
    if max_workers is not None:
        value: Any = max_workers
        source = "max_workers"
    else:
        value = os.environ.get(CONCURRENCY_ENV_VAR, str(DEFAULT_CONCURRENCY))
        source = CONCURRENCY_ENV_VAR
    try:
        if isinstance(value, bool):
            raise ValueError
        workers = int(value)
    except (TypeError, ValueError):
        raise ValidationError(f"{source} must be a positive integer") from None
    if workers < 1:
        raise ValidationError(f"{source} must be a positive integer")
    return workers


def _describe(node: Any) -> str:
    """Return ``id (name, ip)`` of a node for messages."""
    return (
        f"{getattr(node, 'id', '?')} "
        f"({getattr(node, 'vmname', '?')}, {getattr(node, 'ip_address', '?')})"
    )


def run_on_nodes(
    nodes: Iterable[Any],
    fn: Callable[[Any], Any],
    label: str,
    max_workers: Optional[int] = None,
) -> List[Any]:
    """Run ``fn(node)`` for every node concurrently.

    Per-node SSH work is I/O bound and independent, so threads are used. All
    nodes are attempted; failures are aggregated into one error. The number of
    workers is ``max_workers`` or the ``CEPHFORGE_CONNECT_CONCURRENCY``
    environment variable (default 32), never more than the number of nodes.

    Args:
        nodes: Nodes to process.
        fn: Function called with each node.
        label: Name of the operation, used in log and error messages.
        max_workers: Overrides the environment variable.

    Returns:
        The results of ``fn``, in the order of ``nodes``.

    Raises:
        ValidationError: If the concurrency setting is not a positive integer.
        NodeError: If ``fn`` failed for at least one node; the message lists
            the id, name and address of each failed node. Messages of
            non-cephforge exceptions are not included (only their type);
            details are logged at debug level.
    """
    nodes = list(nodes)
    workers = _concurrency(max_workers)
    if not nodes:
        return []
    workers = min(len(nodes), workers)
    log.info("%s: %d nodes (concurrency: %d)", label, len(nodes), workers)
    results: List[Any] = [None] * len(nodes)
    failures: List[str] = []
    done = 0
    pool = ThreadPoolExecutor(max_workers=workers)
    interrupted = False
    try:
        futures = {pool.submit(fn, node): i for i, node in enumerate(nodes)}
        for future in as_completed(futures):
            index = futures[future]
            node = nodes[index]
            try:
                results[index] = future.result()
            except (KeyboardInterrupt, SystemExit):
                raise
            except Exception as err:
                reason = (
                    str(err) if isinstance(err, CephForgeError) else type(err).__name__
                )
                failures.append(f"{_describe(node)}: {reason}")
                log.error("%s failed for %s: %s", label, _describe(node), reason)
                log.debug("%s failure details", label, exc_info=err)
            else:
                done += 1
                if done % PROGRESS_INTERVAL == 0:
                    log.info("%s: %d/%d nodes done", label, done, len(nodes))
    except (KeyboardInterrupt, SystemExit):
        interrupted = True
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    finally:
        if not interrupted:
            pool.shutdown(wait=True)
    if failures:
        raise NodeError(
            f"{label} failed on {len(failures)} of {len(nodes)} nodes: "
            + "; ".join(sorted(failures))
        )
    return results


def boot_disk_of(source: str) -> str:
    """Return the parent disk of the device that holds ``/``.

    Handles ``sdXN``/``vdXN``/``xvdXN``/``hdXN`` and the ``p<N>`` partition
    style of NVMe, MMC and loop devices. Returns an empty string when the
    device is not one of those (for example LVM or device-mapper roots), in
    which case no disk can be excluded safely.
    """
    source = source.strip()
    for pattern in (_P_PARTITION_RE, _PLAIN_PARTITION_RE):
        match = pattern.match(source)
        if match:
            return match.group(1)
    return ""


def read_data_disks(node: Any) -> List[str]:
    """Return the device paths of the data disks of a node.

    The boot disk (the parent disk of the source of the ``/`` mount) is
    excluded. The parent disk is derived per device naming scheme, so NVMe boot
    disks such as ``/dev/nvme0n1p2`` are excluded too, and disks are matched
    exactly.
    Output lines that are not ``/dev/...`` paths are ignored.

    Args:
        node: Object with ``exec_command(cmd, check_ec=...)`` returning
            ``(stdout, stderr, exit status)``, such as ``ClusterNode``.

    Raises:
        SSHError: If a command cannot be run or the boot disk lookup fails.
    """
    out, _, _ = node.exec_command(_BOOT_DISK_CMD)
    boot_disk = boot_disk_of((out.strip().splitlines() or [""])[0])
    if boot_disk:
        log.info("Boot disk found: %s", boot_disk)
    else:
        log.warning("Boot disk of %s could not be determined", _describe(node))

    # grep exits with 1 when the host has no disk at all: not an error.
    out, _, status = node.exec_command(_DISKS_CMD, check_ec=False)
    if status not in (0, 1):
        raise SSHError(f"Unable to list the disks of {_describe(node)}")

    disks: List[str] = []
    for line in out.splitlines():
        fields = line.split()
        if len(fields) != 2:
            continue
        name = fields[0]
        if not _DEVICE_RE.match(name):
            log.warning("Ignoring unexpected disk name on %s", _describe(node))
            continue
        if boot_disk and name == boot_disk:
            continue
        disks.append(name)
    return disks
