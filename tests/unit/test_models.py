"""Tests for cephforge.core.models."""

import os

import pytest

from cephforge.core import models
from cephforge.core.exceptions import NodeError, SSHError, ValidationError
from cephforge.core.models import Cluster, ClusterNode, RolesContainer


def make_node(**overrides):
    kwargs = {
        "id": "node1",
        "hostname": "ceph-run-node1.example.com",
        "ipv4_address": "10.0.0.5",
        "username": "cephuser",
    }
    kwargs.update(overrides)
    return ClusterNode(
        kwargs.pop("id"),
        kwargs.pop("hostname"),
        kwargs.pop("ipv4_address"),
        kwargs.pop("username"),
        **kwargs,
    )


class TestRolesContainer:
    def test_default_is_pool(self):
        assert list(RolesContainer()) == ["pool"]
        assert list(RolesContainer([])) == ["pool"]

    def test_string_role(self):
        assert RolesContainer("mon").to_list() == ["mon"]

    def test_dedupes_and_keeps_order(self):
        roles = RolesContainer(["osd", "mon", "osd", " mgr "])
        assert roles.to_list() == ["osd", "mon", "mgr"]
        roles.extend(["mon", "client"])
        roles.append("osd")
        assert list(roles) == ["osd", "mon", "mgr", "client"]

    @pytest.mark.parametrize("bad", ["", "  ", None, 5])
    def test_rejects_invalid_role(self, bad):
        with pytest.raises(ValidationError):
            RolesContainer(["mon", bad])

    def test_update_role_drops_pool(self):
        roles = RolesContainer()
        roles.update_role(["mon", "osd"])
        assert roles.to_list() == ["mon", "osd"]

    def test_clear_resets_to_pool(self):
        roles = RolesContainer(["mon"])
        roles.clear()
        assert roles.to_list() == ["pool"]

    def test_to_list_excludes_pool(self):
        roles = RolesContainer(["pool", "mon"])
        assert roles.to_list(exclude_pool=True) == ["mon"]
        assert roles.to_list() == ["pool", "mon"]

    def test_to_list_returns_copy(self):
        roles = RolesContainer(["mon"])
        roles.to_list().append("x")
        assert list(roles) == ["mon"]

    def test_remove(self):
        roles = RolesContainer(["mon", "osd"])
        roles.remove("mon")
        assert list(roles) == ["osd"]
        with pytest.raises(ValueError):
            roles.remove("mon")

    def test_sequence_protocol(self):
        roles = RolesContainer(["mon", "osd"])
        assert len(roles) == 2
        assert roles[0] == "mon"
        assert "osd" in roles and "rgw" not in roles

    def test_equality(self):
        roles = RolesContainer(["mon", "osd"])
        assert roles == "mon"
        assert not roles == "rgw"
        assert roles != "rgw"
        assert roles == RolesContainer(["osd", "mon"])
        assert roles == ["osd", "mon"]
        assert roles != ["osd"]
        assert roles != 5

    def test_repr(self):
        assert repr(RolesContainer("mon")) == "RolesContainer(['mon'])"


class TestClusterNode:
    def test_basic_attributes(self):
        node = make_node(
            roles=["mon", "osd"],
            ipv4_subnet="10.0.0.0/24",
            no_of_volumes=3,
            private_key_path="/k/id",
        )
        assert node.id == "node1"
        assert node.hostname == node.vmname == "ceph-run-node1.example.com"
        assert node.shortname == node.vmshortname == "ceph-run-node1"
        assert node.username == "cephuser"
        assert node.root_username == "root"
        assert node.ip_address == "10.0.0.5"
        assert node.subnet == "10.0.0.0/24"
        assert node.roles.to_list() == ["mon", "osd"]
        assert node.no_of_volumes == node.expected_volumes == 3
        assert node.private_key_path == "/k/id"
        assert node.vm_node is None

    def test_defaults(self):
        node = make_node()
        assert node.roles.to_list() == ["pool"]
        assert node.no_of_volumes == 0
        assert node.private_key_path == ""
        assert node.bootstrap_key_path == ""
        assert node.strict_host_key_checking is False

    def test_roles_container_is_used_as_is(self):
        roles = RolesContainer(["mon"])
        assert make_node(roles=roles).roles is roles

    def test_custom_root_user_and_vm_handle(self):
        vm = object()
        node = make_node(root_username="admin", vm_node=vm)
        assert node.root_username == "admin"
        assert node.vm_node is vm

    def test_key_paths_are_expanded(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HOME", str(tmp_path))
        node = make_node(private_key_path="~/k", bootstrap_key_path=" ~/b ")
        assert node.private_key_path == os.path.join(str(tmp_path), "k")
        assert node.bootstrap_key_path == os.path.join(str(tmp_path), "b")

    def test_ipv6_selected_when_enabled(self):
        node = make_node(
            ipv4_subnet="10.0.0.0/24",
            ipv6_address="2001:db8::5",
            ipv6_subnet="2001:db8::/64",
            use_ipv6=True,
        )
        assert node.ip_address == "2001:db8::5"
        assert node.subnet == "2001:db8::/64"
        assert node.ipv4_address == "10.0.0.5"

    def test_ipv6_ignored_when_disabled_or_missing(self):
        node = make_node(ipv6_address="2001:db8::5", ipv6_subnet="2001:db8::/64")
        assert node.ip_address == "10.0.0.5"
        node = make_node(use_ipv6=True, ipv4_subnet="10.0.0.0/24")
        assert node.ip_address == "10.0.0.5"
        assert node.subnet == "10.0.0.0/24"

    @pytest.mark.parametrize(
        "field, value",
        [
            ("id", ""),
            ("hostname", " "),
            ("ipv4_address", None),
            ("username", ""),
            ("no_of_volumes", -1),
            ("no_of_volumes", "3"),
            ("no_of_volumes", True),
        ],
    )
    def test_rejects_invalid_values(self, field, value):
        with pytest.raises(ValidationError):
            make_node(**{field: value})

    def test_repr_has_no_secrets(self):
        node = make_node(
            private_key_password="s3cr3t-pass",
            bootstrap_key_password="b00t-pass",
            private_key_path="/k/id",
        )
        text = repr(node)
        assert "s3cr3t-pass" not in text and "b00t-pass" not in text
        assert "/k/id" not in text
        assert "node1" in text

    def test_connections_are_created_lazily_and_configured(self, monkeypatch):
        created = []

        class FakeConn:
            def __init__(self, host, username, **kwargs):
                self.host, self.username, self.kwargs = host, username, kwargs
                self.connected = self.closed = False
                created.append(self)

            def connect(self):
                self.connected = True

            def close(self):
                self.closed = True

        monkeypatch.setattr(models, "SSHConnection", FakeConn)
        node = make_node(
            private_key_path="/k/id",
            private_key_password="pw",
            strict_host_key_checking=True,
            root_username="rootish",
        )
        assert created == []
        node.connect()
        assert len(created) == 1
        conn = created[0]
        assert (conn.host, conn.username) == ("10.0.0.5", "cephuser")
        assert conn.kwargs == {
            "private_key_path": "/k/id",
            "private_key_password": "pw",
            "strict_host_key_checking": True,
        }
        assert node.connection is conn and conn.connected
        node.connect(root=True)
        assert len(created) == 2
        assert created[1].username == "rootish" and created[1].connected
        assert node.root_connection is created[1]
        node.close()
        assert conn.closed and created[1].closed

    def test_close_without_connections(self):
        make_node().close()

    def test_exec_command_uses_requested_user(self):
        class Conn:
            def __init__(self, name):
                self.name = name
                self.calls = []

            def exec_command(self, cmd, timeout):
                self.calls.append((cmd, timeout))
                return self.name, "", 0

        node = make_node()
        node._connection, node._root_connection = Conn("user"), Conn("root")
        assert node.exec_command("id") == ("user", "", 0)
        assert node.exec_command("id", timeout=5, as_root=True) == ("root", "", 0)
        assert node._connection.calls == [("id", 600)]
        assert node._root_connection.calls == [("id", 5)]

    def test_exec_command_passes_stdin_only_when_given(self):
        class Conn:
            def __init__(self):
                self.calls = []

            def exec_command(self, cmd, timeout, **kwargs):
                self.calls.append((cmd, kwargs))
                return "", "", 0

        node = make_node()
        node._connection = Conn()
        node.exec_command("cat")
        node.exec_command("cat", stdin="data")
        assert node._connection.calls == [("cat", {}), ("cat", {"stdin": "data"})]

    def test_exec_command_non_zero_status(self):
        class Conn:
            def exec_command(self, cmd, timeout):
                return "", "boom secret-output", 3

        node = make_node()
        node._connection = Conn()
        with pytest.raises(SSHError) as excinfo:
            node.exec_command("false")
        assert "exit status 3" in str(excinfo.value)
        assert "node1" in str(excinfo.value)
        assert "secret-output" not in str(excinfo.value)
        assert node.exec_command("false", check_ec=False) == (
            "",
            "boom secret-output",
            3,
        )

    def test_get_data_disks_delegates(self, monkeypatch):
        monkeypatch.setattr(models, "read_data_disks", lambda n: ["/dev/vdb"])
        assert make_node().get_data_disks() == ["/dev/vdb"]


class TestCluster:
    def test_nodes_iteration_and_lookup(self):
        n1, n2 = make_node(id="node1"), make_node(id="node2")
        cluster = Cluster("ceph", [n1, n2], use_ipv6=True)
        assert cluster.name == "ceph" and cluster.use_ipv6 is True
        assert list(cluster) == [n1, n2]
        assert len(cluster) == 2
        assert cluster.get_node_by_id("node2") is n2
        assert "ceph" in repr(cluster)

    def test_empty_cluster(self):
        cluster = Cluster("ceph")
        assert list(cluster) == [] and not cluster.use_ipv6

    def test_add_node(self):
        cluster = Cluster("ceph")
        node = make_node()
        cluster.add_node(node)
        assert cluster.nodes == [node]

    def test_duplicate_node_id_rejected(self):
        with pytest.raises(ValidationError):
            Cluster("ceph", [make_node(), make_node()])

    def test_unknown_node_id(self):
        with pytest.raises(NodeError):
            Cluster("ceph").get_node_by_id("node9")

    @pytest.mark.parametrize("name", ["", "  ", None])
    def test_invalid_name(self, name):
        with pytest.raises(ValidationError):
            Cluster(name)

    def test_close_closes_all_nodes(self):
        closed = []

        class Conn:
            def __init__(self, ident):
                self.ident = ident

            def close(self):
                closed.append(self.ident)

        n1, n2 = make_node(id="node1"), make_node(id="node2")
        n1._connection, n2._root_connection = Conn("a"), Conn("b")
        Cluster("ceph", [n1, n2]).close()
        assert sorted(closed) == ["a", "b"]
