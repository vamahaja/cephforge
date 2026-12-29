"""Tests for cephforge.core.ssh (paramiko is mocked, no network is used)."""

import logging
import threading
from unittest import mock

import paramiko
import pytest

from cephforge.core import ssh
from cephforge.core.exceptions import NodeError, SSHError, ValidationError
from cephforge.core.ssh import SSHConnection

PASSPHRASE = "pa55-phrase-XYZ"


class ListHandler(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)

    @property
    def text(self):
        return "\n".join(r.getMessage() for r in self.records)


@pytest.fixture
def logs():
    handler = ListHandler()
    logger = logging.getLogger("cephforge.ssh")
    old_level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    yield handler
    logger.removeHandler(handler)
    logger.setLevel(old_level)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(ssh, "_host_key_note_logged", False)
    monkeypatch.delenv(ssh.CONCURRENCY_ENV_VAR, raising=False)
    monkeypatch.setattr(ssh.time, "sleep", lambda s: None)


class FakeChannel:
    def __init__(self, out=b"", err=b"", status=0, never_exits=False):
        self._out, self._err = out, err
        self.status = status
        self.never_exits = never_exits
        self.command = None
        self.sent = None
        self.write_closed = False
        self.closed = False

    def exec_command(self, cmd):
        self.command = cmd

    def sendall(self, data):
        self.sent = data

    def shutdown_write(self):
        self.write_closed = True

    def exit_status_ready(self):
        return not self.never_exits

    def recv_exit_status(self):
        return self.status

    def recv_ready(self):
        return bool(self._out)

    def recv(self, n):
        data, self._out = self._out[:n], self._out[n:]
        return data

    def recv_stderr_ready(self):
        return bool(self._err)

    def recv_stderr(self, n):
        data, self._err = self._err[:n], self._err[n:]
        return data

    def close(self):
        self.closed = True


def make_client(channel=None, connect_side_effect=None):
    client = mock.MagicMock(name="SSHClient")
    client.connect.side_effect = connect_side_effect
    transport = mock.MagicMock()
    transport.is_active.return_value = True
    transport.open_session.return_value = channel or FakeChannel()
    client.get_transport.return_value = transport
    return client


@pytest.fixture
def clients(monkeypatch):
    """Patch SSHClient; every constructed client is appended to the list."""
    created = type("Clients", (list,), {})()
    queue = []

    def factory():
        client = queue.pop(0) if queue else make_client()
        created.append(client)
        return client

    monkeypatch.setattr(ssh.paramiko, "SSHClient", factory)
    created.queue = queue
    return created


def failing_clients(count):
    return [make_client(connect_side_effect=OSError("down")) for _ in range(count)]


def conn(**kwargs):
    kwargs.setdefault("initial_delay", 0)
    return SSHConnection("10.0.0.5", "cephuser", **kwargs)


class TestSSHConnectionInit:
    @pytest.mark.parametrize(
        "host, username, extra",
        [
            ("", "u", {}),
            ("h", " ", {}),
            ("h", "u", {"connect_timeout": 0}),
            ("h", "u", {"max_attempts": 0}),
            ("h", "u", {"initial_delay": -1}),
        ],
    )
    def test_invalid_values(self, host, username, extra):
        with pytest.raises(ValidationError):
            SSHConnection(host, username, **extra)

    def test_repr_has_no_secrets(self):
        c = conn(private_key_path="/k/id", private_key_password=PASSPHRASE)
        assert PASSPHRASE not in repr(c)
        assert "/k/id" not in repr(c)

    def test_key_path_expanded(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HOME", str(tmp_path))
        assert conn(private_key_path="~/k").private_key_path == f"{tmp_path}/k"


class TestConnect:
    def test_success_with_key_and_passphrase(self, clients, monkeypatch):
        key = object()
        from_path = mock.Mock(return_value=key)
        monkeypatch.setattr(ssh.paramiko.PKey, "from_path", from_path)
        c = conn(private_key_path="/k/id", private_key_password=PASSPHRASE)
        c.connect()
        from_path.assert_called_once_with("/k/id", PASSPHRASE.encode())
        assert len(clients) == 1
        kwargs = clients[0].connect.call_args.kwargs
        assert kwargs["hostname"] == "10.0.0.5"
        assert kwargs["username"] == "cephuser"
        assert kwargs["pkey"] is key
        assert kwargs["allow_agent"] is False
        assert kwargs["look_for_keys"] is False
        assert kwargs["timeout"] == ssh.DEFAULT_CONNECT_TIMEOUT
        assert "password" not in kwargs and "passphrase" not in kwargs
        assert c.is_active

    @pytest.mark.parametrize("key_type", ["rsa", "ecdsa", "ed25519"])
    def test_loads_real_key_types(self, clients, tmp_path, key_type):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

        if key_type == "rsa":
            private = rsa.generate_private_key(65537, 2048)
        elif key_type == "ecdsa":
            private = ec.generate_private_key(ec.SECP256R1())
        else:
            private = ed25519.Ed25519PrivateKey.generate()
        path = tmp_path / "key"
        path.write_bytes(
            private.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.OpenSSH,
                serialization.BestAvailableEncryption(PASSPHRASE.encode()),
            )
        )
        conn(private_key_path=str(path), private_key_password=PASSPHRASE).connect()
        assert isinstance(clients[0].connect.call_args.kwargs["pkey"], paramiko.PKey)

    def test_without_key_uses_default_keys(self, clients):
        conn().connect()
        kwargs = clients[0].connect.call_args.kwargs
        assert kwargs["pkey"] is None and kwargs["look_for_keys"] is True

    def test_connect_is_noop_when_active(self, clients):
        c = conn()
        c.connect()
        c.connect()
        assert len(clients) == 1

    def test_retries_then_succeeds(self, clients, monkeypatch):
        sleeps = []
        monkeypatch.setattr(ssh.time, "sleep", sleeps.append)
        clients.queue.extend(failing_clients(2) + [make_client()])
        c = conn(initial_delay=1, max_delay=3)
        c.connect()
        assert len(clients) == 3
        assert sleeps == [1, 2]
        assert clients[0].close.called and clients[1].close.called
        assert c.is_active

    def test_backoff_is_capped(self, clients, monkeypatch):
        sleeps = []
        monkeypatch.setattr(ssh.time, "sleep", sleeps.append)
        clients.queue.extend(failing_clients(5))
        with pytest.raises(SSHError):
            conn(max_attempts=5, initial_delay=2, max_delay=5).connect()
        assert sleeps == [2, 4, 5, 5]

    def test_failure_after_max_attempts(self, clients, logs):
        clients.queue.extend(failing_clients(3))
        c = conn(max_attempts=3)
        with pytest.raises(SSHError) as excinfo:
            c.connect()
        assert len(clients) == 3
        assert "3 attempt" in str(excinfo.value)
        assert "10.0.0.5" in str(excinfo.value)
        assert "down" not in str(excinfo.value)
        assert "down" in logs.text  # details at debug level
        assert not c.is_active

    def test_auth_failure_is_wrapped(self, clients):
        clients.queue.append(
            make_client(connect_side_effect=paramiko.AuthenticationException("bad"))
        )
        with pytest.raises(SSHError):
            conn(max_attempts=1).connect()

    def test_unreadable_key_raises_without_secrets(self, clients, monkeypatch, logs):
        def boom(path, password=None):
            raise ValueError(f"cannot decrypt with {password}")

        monkeypatch.setattr(ssh.paramiko.PKey, "from_path", boom)
        c = conn(private_key_path="/k/id", private_key_password=PASSPHRASE)
        with pytest.raises(SSHError) as excinfo:
            c.connect()
        assert PASSPHRASE not in str(excinfo.value)
        assert PASSPHRASE not in logs.text
        assert clients == []

    def test_rejected_host_key_is_not_retried(self, clients):
        clients.queue.append(
            make_client(
                connect_side_effect=paramiko.SSHException(
                    "Server '10.0.0.5' not found in known_hosts"
                )
            )
        )
        with pytest.raises(SSHError) as excinfo:
            conn(max_attempts=5, strict_host_key_checking=True).connect()
        assert len(clients) == 1
        assert "host key" in str(excinfo.value)

    def test_bad_host_key_exception_is_not_retried(self, clients):
        clients.queue.append(
            make_client(
                connect_side_effect=paramiko.BadHostKeyException(
                    "h", mock.MagicMock(), mock.MagicMock()
                )
            )
        )
        with pytest.raises(SSHError):
            conn(max_attempts=5).connect()
        assert len(clients) == 1

    def test_passphrase_never_logged_or_in_errors(self, clients, monkeypatch, logs):
        monkeypatch.setattr(ssh.paramiko.PKey, "from_path", lambda p, pw=None: object())
        clients.queue.extend(failing_clients(2))
        c = conn(
            private_key_path="/k/id",
            private_key_password=PASSPHRASE,
            max_attempts=2,
        )
        with pytest.raises(SSHError) as excinfo:
            c.connect()
        assert PASSPHRASE not in str(excinfo.value)
        assert PASSPHRASE not in logs.text
        assert PASSPHRASE not in repr(c)


class TestHostKeyPolicy:
    def test_default_auto_accepts_and_notes_once(self, clients, logs):
        conn().connect()
        conn().connect()
        client = clients[0]
        policy = client.set_missing_host_key_policy.call_args.args[0]
        assert isinstance(policy, paramiko.AutoAddPolicy)
        client.load_system_host_keys.assert_not_called()
        notes = [
            r
            for r in logs.records
            if r.levelno == logging.WARNING and "accepted automatically" in r.msg
        ]
        assert len(notes) == 1

    def test_strict_uses_known_hosts_and_rejects_unknown(self, clients, logs):
        conn(strict_host_key_checking=True).connect()
        client = clients[0]
        policy = client.set_missing_host_key_policy.call_args.args[0]
        assert isinstance(policy, paramiko.RejectPolicy)
        assert client.load_system_host_keys.call_count == 2
        client.load_system_host_keys.assert_any_call()
        client.load_system_host_keys.assert_any_call(ssh.SYSTEM_KNOWN_HOSTS)
        assert not any("accepted automatically" in r.msg for r in logs.records)

    def test_strict_tolerates_missing_system_known_hosts(self, clients):
        def load(*args):
            if args:
                raise FileNotFoundError

        client = make_client()
        client.load_system_host_keys.side_effect = load
        clients.queue.append(client)
        conn(strict_host_key_checking=True).connect()
        assert client.connect.called


class TestExecCommand:
    def test_returns_output_and_status(self, clients):
        channel = FakeChannel(out=b"hello\n", err=b"warn\n", status=2)
        clients.queue.append(make_client(channel))
        out, err, status = conn().exec_command("echo hello")
        assert (out, err, status) == ("hello\n", "warn\n", 2)
        assert channel.command == "echo hello"
        assert channel.closed

    def test_stdin_is_sent_and_closed(self, clients):
        channel = FakeChannel()
        clients.queue.append(make_client(channel))
        conn().exec_command("cat > f", stdin="s\u00e9cret")
        assert channel.sent == "s\u00e9cret".encode()
        assert channel.write_closed
        assert channel.command == "cat > f"

    def test_nothing_is_sent_without_stdin(self, clients):
        channel = FakeChannel()
        clients.queue.append(make_client(channel))
        conn().exec_command("id")
        assert channel.sent is None and not channel.write_closed

    def test_non_utf8_output_is_replaced(self, clients):
        clients.queue.append(make_client(FakeChannel(out=b"a\xffb")))
        assert conn().exec_command("x")[0] == "a\ufffdb"

    def test_connects_implicitly_and_reuses_connection(self, clients):
        c = conn()
        c.exec_command("a")
        c.exec_command("b")
        assert len(clients) == 1

    def test_timeout(self, clients, monkeypatch):
        channel = FakeChannel(never_exits=True)
        clients.queue.append(make_client(channel))
        ticks = iter(range(0, 1000, 5))
        monkeypatch.setattr(ssh.time, "monotonic", lambda: next(ticks))
        with pytest.raises(SSHError) as excinfo:
            conn().exec_command("sleep 99", timeout=10)
        assert "timed out" in str(excinfo.value)
        assert channel.closed

    def test_channel_failure_is_wrapped(self, clients):
        client = make_client()
        client.get_transport.return_value.open_session.side_effect = OSError("eof")
        clients.queue.append(client)
        with pytest.raises(SSHError) as excinfo:
            conn().exec_command("id")
        assert "eof" not in str(excinfo.value)

    @pytest.mark.parametrize("cmd, timeout", [("", 5), ("  ", 5), ("id", 0), (None, 5)])
    def test_invalid_arguments(self, clients, cmd, timeout):
        with pytest.raises(ValidationError):
            conn().exec_command(cmd, timeout=timeout)


class TestContextManager:
    def test_connects_and_closes(self, clients):
        with conn() as c:
            assert c.is_active
        assert clients[0].close.called
        assert not c.is_active

    def test_closes_on_error(self, clients):
        with pytest.raises(RuntimeError):
            with conn():
                raise RuntimeError("x")
        assert clients[0].close.called

    def test_close_is_idempotent(self, clients):
        c = conn()
        c.close()
        c.connect()
        c.close()
        c.close()
        assert clients[0].close.call_count == 1

    def test_close_swallows_errors(self, clients):
        c = conn()
        c.connect()
        clients[0].close.side_effect = OSError("x")
        c.close()


class FakeNode:
    def __init__(self, node_id, ip="10.0.0.1"):
        self.id = node_id
        self.vmname = f"vm-{node_id}"
        self.ip_address = ip


class TestRunOnNodes:
    def test_empty(self):
        assert ssh.run_on_nodes([], lambda n: None, "connect") == []

    def test_success_returns_results_in_order(self):
        nodes = [FakeNode(f"node{i}") for i in range(5)]
        result = ssh.run_on_nodes(nodes, lambda n: n.id.upper(), "connect")
        assert result == [f"NODE{i}" for i in range(5)]

    def test_all_nodes_attempted_and_failures_aggregated(self):
        nodes = [FakeNode(f"node{i}", f"10.0.0.{i}") for i in range(4)]
        seen = []

        def fn(node):
            seen.append(node.id)
            if node.id in ("node1", "node3"):
                raise SSHError(f"cannot reach {node.ip_address}")

        with pytest.raises(NodeError) as excinfo:
            ssh.run_on_nodes(nodes, fn, "connect")
        message = str(excinfo.value)
        assert sorted(seen) == ["node0", "node1", "node2", "node3"]
        assert "connect failed on 2 of 4 nodes" in message
        assert "node1 (vm-node1, 10.0.0.1): cannot reach 10.0.0.1" in message
        assert "node3 (vm-node3, 10.0.0.3)" in message
        assert "node0" not in message

    def test_unexpected_errors_report_type_only(self, logs):
        def fn(node):
            raise RuntimeError("password=hunter2 leaked")

        with pytest.raises(NodeError) as excinfo:
            ssh.run_on_nodes([FakeNode("node1")], fn, "connect")
        assert "RuntimeError" in str(excinfo.value)
        assert "hunter2" not in str(excinfo.value)
        assert "hunter2" not in logs.text

    def test_keyboard_interrupt_propagates(self):
        def fn(node):
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            ssh.run_on_nodes([FakeNode("node1")], fn, "connect")

    def test_default_concurrency_is_32_capped_by_node_count(self, logs):
        ssh.run_on_nodes([FakeNode("a"), FakeNode("b")], lambda n: None, "connect")
        assert "2 nodes (concurrency: 2)" in logs.text
        logs.records.clear()
        nodes = [FakeNode(f"n{i}") for i in range(40)]
        ssh.run_on_nodes(nodes, lambda n: None, "connect")
        assert "40 nodes (concurrency: 32)" in logs.text

    def test_env_var_sets_concurrency(self, monkeypatch, logs):
        monkeypatch.setenv(ssh.CONCURRENCY_ENV_VAR, "3")
        nodes = [FakeNode(f"n{i}") for i in range(10)]
        lock = threading.Lock()
        state = {"active": 0, "peak": 0}

        def fn(node):
            with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            threading.Event().wait(0.02)
            with lock:
                state["active"] -= 1

        ssh.run_on_nodes(nodes, fn, "connect")
        assert "10 nodes (concurrency: 3)" in logs.text
        assert 1 <= state["peak"] <= 3

    def test_max_workers_argument_overrides_env(self, monkeypatch, logs):
        monkeypatch.setenv(ssh.CONCURRENCY_ENV_VAR, "bogus")
        nodes = [FakeNode(f"n{i}") for i in range(4)]
        ssh.run_on_nodes(nodes, lambda n: None, "connect", max_workers=2)
        assert "4 nodes (concurrency: 2)" in logs.text

    @pytest.mark.parametrize("value", ["0", "-1", "abc", "", "1.5"])
    def test_invalid_env_var(self, monkeypatch, value):
        monkeypatch.setenv(ssh.CONCURRENCY_ENV_VAR, value)
        with pytest.raises(ValidationError) as excinfo:
            ssh.run_on_nodes([FakeNode("n")], lambda n: None, "connect")
        assert ssh.CONCURRENCY_ENV_VAR in str(excinfo.value)

    @pytest.mark.parametrize("value", [0, -2, "x", True])
    def test_invalid_max_workers(self, value):
        with pytest.raises(ValidationError):
            ssh.run_on_nodes([FakeNode("n")], lambda n: None, "c", max_workers=value)

    def test_invalid_env_var_checked_even_for_no_nodes(self, monkeypatch):
        monkeypatch.setenv(ssh.CONCURRENCY_ENV_VAR, "0")
        with pytest.raises(ValidationError):
            ssh.run_on_nodes([], lambda n: None, "connect")

    def test_progress_logged_every_ten_nodes(self, logs):
        nodes = [FakeNode(f"n{i}") for i in range(25)]
        ssh.run_on_nodes(nodes, lambda n: None, "connect", max_workers=4)
        progress = [r.getMessage() for r in logs.records if "nodes done" in r.msg]
        assert progress == ["connect: 10/25 nodes done", "connect: 20/25 nodes done"]


class DiskNode:
    """Node double answering the two disk commands."""

    id = "node1"
    vmname = "vm-node1"
    ip_address = "10.0.0.1"

    def __init__(self, boot="/dev/vda1\n", disks="", disk_status=0, boot_error=None):
        self.boot, self.disks, self.disk_status = boot, disks, disk_status
        self.boot_error = boot_error
        self.commands = []

    def exec_command(self, cmd, **kwargs):
        self.commands.append((cmd, kwargs))
        if cmd == ssh._BOOT_DISK_CMD:
            if self.boot_error:
                raise self.boot_error
            return self.boot, "", 0
        return self.disks, "", self.disk_status


class TestReadDataDisks:
    def test_excludes_boot_disk(self):
        node = DiskNode(disks="/dev/vda disk\n/dev/vdb disk\n/dev/vdc disk\n")
        assert ssh.read_data_disks(node) == ["/dev/vdb", "/dev/vdc"]
        assert node.commands[0][0] == "findmnt -v -n -T / -o SOURCE"
        assert node.commands[1][0] == "lsblk -np -r -o name,type | grep disk"

    def test_boot_disk_with_partition_digits_stripped(self):
        node = DiskNode(boot="/dev/sda3\n", disks="/dev/sda disk\n/dev/sdb disk\n")
        assert ssh.read_data_disks(node) == ["/dev/sdb"]

    def test_empty_output_returns_empty_list(self):
        assert ssh.read_data_disks(DiskNode(disks="", disk_status=1)) == []
        assert ssh.read_data_disks(DiskNode(disks="\n\n")) == []

    def test_only_boot_disk(self):
        assert ssh.read_data_disks(DiskNode(disks="/dev/vda disk\n")) == []

    def test_ignores_blank_and_malformed_lines(self, logs):
        node = DiskNode(
            disks="\n/dev/vdb disk\nweird\n/dev/vdc disk extra\n$(id) disk\n"
        )
        assert ssh.read_data_disks(node) == ["/dev/vdb"]
        assert "unexpected disk name" in logs.text
        assert "$(id)" not in logs.text

    def test_nvme_boot_disk_is_excluded(self):
        node = DiskNode(
            boot="/dev/nvme0n1p2\n",
            disks="/dev/nvme0n1 disk\n/dev/nvme1n1 disk\n",
        )
        assert ssh.read_data_disks(node) == ["/dev/nvme1n1"]

    def test_mmc_boot_disk_is_excluded(self):
        node = DiskNode(
            boot="/dev/mmcblk0p1\n",
            disks="/dev/mmcblk0 disk\n/dev/sda disk\n",
        )
        assert ssh.read_data_disks(node) == ["/dev/sda"]

    def test_boot_disk_matched_exactly_not_by_substring(self):
        node = DiskNode(boot="/dev/vda1\n", disks="/dev/vda disk\n/dev/vdaa disk\n")
        assert ssh.read_data_disks(node) == ["/dev/vdaa"]

    def test_unsupported_boot_source_excludes_nothing(self, logs):
        node = DiskNode(
            boot="/dev/mapper/rhel-root\n", disks="/dev/vda disk\n/dev/vdb disk\n"
        )
        assert ssh.read_data_disks(node) == ["/dev/vda", "/dev/vdb"]
        assert "could not be determined" in logs.text

    def test_unknown_boot_disk_returns_all_disks(self, logs):
        node = DiskNode(boot="\n", disks="/dev/vda disk\n/dev/vdb disk\n")
        assert ssh.read_data_disks(node) == ["/dev/vda", "/dev/vdb"]
        assert "could not be determined" in logs.text

    def test_listing_failure(self):
        with pytest.raises(SSHError):
            ssh.read_data_disks(DiskNode(disk_status=127))

    def test_boot_lookup_error_propagates(self):
        with pytest.raises(SSHError):
            ssh.read_data_disks(DiskNode(boot_error=SSHError("no")))

    def test_disk_command_does_not_check_exit_code(self):
        node = DiskNode(disks="/dev/vdb disk\n")
        ssh.read_data_disks(node)
        assert node.commands[1][1] == {"check_ec": False}


class TestBootDiskOf:
    @pytest.mark.parametrize(
        "source, expected",
        [
            ("/dev/sda3", "/dev/sda"),
            ("/dev/vda1", "/dev/vda"),
            ("/dev/vda", "/dev/vda"),
            ("/dev/xvda2", "/dev/xvda"),
            ("/dev/hda1", "/dev/hda"),
            ("/dev/nvme0n1p2", "/dev/nvme0n1"),
            ("/dev/nvme0n1", "/dev/nvme0n1"),
            ("/dev/mmcblk0p1", "/dev/mmcblk0"),
            ("/dev/loop0p1", "/dev/loop0"),
            ("  /dev/sdb1  ", "/dev/sdb"),
            ("/dev/mapper/rhel-root", ""),
            ("/dev/dm-0", ""),
            ("overlay", ""),
            ("", ""),
        ],
    )
    def test_parent_disk(self, source, expected):
        assert ssh.boot_disk_of(source) == expected
