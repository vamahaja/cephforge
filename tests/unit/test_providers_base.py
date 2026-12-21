"""Tests for cephforge.providers.base."""

import logging

import pytest

from cephforge.core.exceptions import NodeError, ValidationError
from cephforge.core.models import ClusterNode, RolesContainer
from cephforge.providers.base import (
    DEFAULT_POST_CREATE_WAIT,
    WIN_ISCSI_ROLE,
    CloudProvider,
    SSHSettings,
    VMNode,
    to_cluster_nodes,
)


class _ConcreteProvider(CloudProvider):
    """Minimal concrete subclass for instantiation tests."""

    name = "test-cloud"

    def __init__(self, cloud_cred=None, custom_config=None):
        self.cloud_cred = cloud_cred or {}
        self.custom_config = custom_config or {}

    def validate_credentials(self):
        pass  # no-op for tests

    def create_nodes(
        self, cluster_conf, vm_conf, run_id, instances_name, custom_config
    ):
        return {}

    def destroy_nodes(self, cluster_conf, instances_name, custom_config, dry_run=False):
        return {}

    def ssh_settings(self, vm_node):
        return SSHSettings(username="cephuser", private_key_path="/key")


class _StubVM:
    """Minimal VMNode-like object for to_cluster_nodes tests."""

    def __init__(
        self,
        ip_address="10.0.0.1",
        hostname="node1.example.com",
        subnet="10.0.0.0/24",
        role=None,
        no_of_volumes=0,
        node_id="node1",
        ipv6_address=None,
        ipv6_subnet=None,
    ):
        self.ip_address = ip_address
        self.hostname = hostname
        self.subnet = subnet
        self.role = role if role is not None else RolesContainer(["mon"])
        self.no_of_volumes = no_of_volumes
        self.id = node_id
        self.ipv6_address = ipv6_address
        self.ipv6_subnet = ipv6_subnet

    def delete(self):
        pass


def _default_ssh_fn(vm):
    return SSHSettings(username="cephuser", private_key_path="/tmp/key")


class TestVMNode:
    def test_delete_raises_not_implemented(self):
        vm = VMNode()
        with pytest.raises(NotImplementedError):
            vm.delete()

    def test_annotations_exist(self):
        """VMNode must declare the required attributes or properties."""
        annotations = VMNode.__annotations__
        for attr in ("ip_address", "hostname", "subnet", "role", "no_of_volumes", "id"):
            assert attr in annotations or isinstance(
                getattr(VMNode, attr, None), property
            ), f"Missing attribute or property: {attr}"


class TestSSHSettings:
    def test_defaults(self):
        s = SSHSettings(username="cephuser")
        assert s.root_username == "root"
        assert s.private_key_path == ""
        assert s.private_key_password == ""
        assert s.bootstrap_key_path == ""
        assert s.bootstrap_key_password == ""

    def test_all_fields(self):
        s = SSHSettings(
            username="cephuser",
            root_username="admin",
            private_key_path="/key",
            private_key_password="secret",
            bootstrap_key_path="/boot",
            bootstrap_key_password="boot-secret",
        )
        assert s.username == "cephuser"
        assert s.root_username == "admin"
        assert s.private_key_path == "/key"
        assert s.private_key_password == "secret"
        assert s.bootstrap_key_path == "/boot"
        assert s.bootstrap_key_password == "boot-secret"


class TestCloudProviderABC:
    def test_cannot_instantiate_bare_abc(self):
        """CloudProvider itself cannot be instantiated (abstractmethods)."""
        with pytest.raises(TypeError):
            CloudProvider()  # type: ignore[abstract]

    def test_concrete_subclass_instantiable(self):
        p = _ConcreteProvider()
        assert p is not None

    def test_post_create_wait_default(self):
        p = _ConcreteProvider()
        assert p.post_create_wait_seconds == DEFAULT_POST_CREATE_WAIT

    def test_subclass_missing_name_still_works(self):
        """Subclass can omit name and still be instantiable (not checked here)."""

        class _NoName(CloudProvider):
            def validate_credentials(self):
                pass

            def create_nodes(self, cc, inv, run_id, inst, cc2):
                return {}

            def destroy_nodes(self, cc, inst, cc2, dry_run=False):
                return {}

            def ssh_settings(self, vm):
                return SSHSettings(username="u")

        # No name set – that's fine from the ABC's point of view.
        p = _NoName()
        assert not hasattr(p, "name") or p.__class__.name is CloudProvider.__dict__.get(
            "name", None
        )

    def test_subclass_missing_abstract_method_raises(self):
        """Missing an abstract method prevents instantiation."""
        with pytest.raises(TypeError):

            class _Partial(CloudProvider):
                name = "partial"

                def validate_credentials(self):
                    pass

                def create_nodes(self, cc, inv, run_id, inst, cc2):
                    return {}

                # ssh_settings not implemented

            _Partial()

    def test_post_create_wait_override(self):
        class _FastCloud(CloudProvider):
            name = "fast"
            post_create_wait_seconds = 5

            def validate_credentials(self):
                pass

            def create_nodes(self, cc, inv, run_id, inst, cc2):
                return {}

            def destroy_nodes(self, cc, inst, cc2, dry_run=False):
                return {}

            def ssh_settings(self, vm):
                return SSHSettings(username="u")

        p = _FastCloud()
        assert p.post_create_wait_seconds == 5


class TestToClusterNodes:
    def test_basic_mapping(self):
        vm = _StubVM()
        nodes = to_cluster_nodes({"node1": vm}, _default_ssh_fn)
        assert "node1" in nodes
        node = nodes["node1"]
        assert isinstance(node, ClusterNode)
        assert node.id == "node1"
        assert node.hostname == "node1.example.com"
        assert node.ipv4_address == "10.0.0.1"
        assert node.username == "cephuser"

    def test_roles_mapping(self):
        vm = _StubVM(role=RolesContainer(["mon", "mgr"]))
        nodes = to_cluster_nodes({"node1": vm}, _default_ssh_fn)
        node = nodes["node1"]
        assert "mon" in node.roles
        assert "mgr" in node.roles

    def test_no_of_volumes(self):
        vm = _StubVM(no_of_volumes=3)
        nodes = to_cluster_nodes({"node1": vm}, _default_ssh_fn)
        assert nodes["node1"].no_of_volumes == 3

    def test_ssh_key_override_replaces_provider_key(self):
        vm = _StubVM()
        nodes = to_cluster_nodes(
            {"node1": vm},
            _default_ssh_fn,
            ssh_private_key_override="/override/key",
        )
        assert nodes["node1"].private_key_path == "/override/key"

    def test_ssh_key_provider_fallback_when_no_override(self):
        vm = _StubVM()
        nodes = to_cluster_nodes({"node1": vm}, _default_ssh_fn)
        assert nodes["node1"].private_key_path == "/tmp/key"

    def test_win_iscsi_node_skipped_with_warning(self, caplog):
        vm_win = _StubVM(role=RolesContainer([WIN_ISCSI_ROLE]))
        vm_ok = _StubVM(node_id="node2", role=RolesContainer(["mon"]))

        with caplog.at_level(logging.WARNING, logger="cephforge.providers.base"):
            nodes = to_cluster_nodes({"node1": vm_win, "node2": vm_ok}, _default_ssh_fn)

        assert "node1" not in nodes
        assert "node2" in nodes
        records = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(records) == 1
        assert WIN_ISCSI_ROLE in records[0].getMessage()

    def test_win_iscsi_mixed_roles_not_skipped(self, caplog):
        """A node with win-iscsi-clients PLUS another role is NOT skipped."""
        vm = _StubVM(role=RolesContainer([WIN_ISCSI_ROLE, "mon"]))
        with caplog.at_level(logging.WARNING, logger="cephforge.providers.base"):
            nodes = to_cluster_nodes({"node1": vm}, _default_ssh_fn)
        assert "node1" in nodes
        assert not caplog.records

    def test_ipv6_routing(self):
        vm = _StubVM(
            ipv6_address="2001:db8::1",
            ipv6_subnet="2001:db8::/64",
        )
        nodes_v6 = to_cluster_nodes({"node1": vm}, _default_ssh_fn, use_ipv6=True)
        assert nodes_v6["node1"].ip_address == "2001:db8::1"
        assert nodes_v6["node1"].subnet == "2001:db8::/64"

        nodes_v4 = to_cluster_nodes({"node1": vm}, _default_ssh_fn, use_ipv6=False)
        assert nodes_v4["node1"].ip_address == "10.0.0.1"

    def test_ipv6_absent_falls_back_to_ipv4(self):
        vm = _StubVM()  # no ipv6_address
        nodes = to_cluster_nodes({"node1": vm}, _default_ssh_fn, use_ipv6=True)
        assert nodes["node1"].ip_address == "10.0.0.1"

    def test_strict_host_key_checking_propagated(self):
        vm = _StubVM()
        nodes = to_cluster_nodes(
            {"node1": vm}, _default_ssh_fn, strict_host_key_checking=True
        )
        assert nodes["node1"].strict_host_key_checking is True

    def test_empty_vms(self):
        nodes = to_cluster_nodes({}, _default_ssh_fn)
        assert nodes == {}

    def test_multiple_nodes_ordered(self):
        vms = {
            "node1": _StubVM(node_id="node1", ip_address="10.0.0.1"),
            "node2": _StubVM(node_id="node2", ip_address="10.0.0.2"),
            "node3": _StubVM(node_id="node3", ip_address="10.0.0.3"),
        }
        nodes = to_cluster_nodes(vms, _default_ssh_fn)
        assert list(nodes.keys()) == ["node1", "node2", "node3"]

    def test_ssh_settings_error_raises_node_error(self):
        def _bad_fn(vm):
            raise RuntimeError("cred vault unavailable")

        vm = _StubVM()
        with pytest.raises(NodeError, match="ssh_settings"):
            to_cluster_nodes({"node1": vm}, _bad_fn)

    def test_role_as_string_list(self):
        """Roles passed as a plain list (not RolesContainer) are accepted."""
        vm = _StubVM(role=["mon", "osd"])
        nodes = to_cluster_nodes({"node1": vm}, _default_ssh_fn)
        assert "mon" in nodes["node1"].roles
        assert "osd" in nodes["node1"].roles

    def test_bootstrap_key_propagated(self):
        def _ssh_fn(vm):
            return SSHSettings(
                username="cephuser",
                private_key_path="/key",
                bootstrap_key_path="/boot/key",
                bootstrap_key_password="boot-pass",
            )

        vm = _StubVM()
        nodes = to_cluster_nodes({"node1": vm}, _ssh_fn)
        assert nodes["node1"].bootstrap_key_path == "/boot/key"
        assert nodes["node1"].bootstrap_key_password == "boot-pass"

    def test_extra_roles_added(self):
        vm = _StubVM(role=RolesContainer(["mon"]))
        nodes = to_cluster_nodes(
            {"node1": vm},
            _default_ssh_fn,
            extra_roles={"node1": ["mgr"]},
        )
        assert "mgr" in nodes["node1"].roles

    def test_vm_node_handle_stored(self):
        vm = _StubVM()
        nodes = to_cluster_nodes({"node1": vm}, _default_ssh_fn)
        assert nodes["node1"].vm_node is vm

    def test_node_id_from_vm_attribute(self):
        """When vm.id differs from node_key, vm.id wins."""
        vm = _StubVM(node_id="custom-id")
        nodes = to_cluster_nodes({"node1": vm}, _default_ssh_fn)
        assert nodes["node1"].id == "custom-id"

    def test_root_username_propagated(self):
        def _ssh_fn(vm):
            return SSHSettings(username="cephuser", root_username="admin")

        vm = _StubVM()
        nodes = to_cluster_nodes({"node1": vm}, _ssh_fn)
        assert nodes["node1"].root_username == "admin"

    def test_validation_error_on_bad_ip(self):
        vm = _StubVM(ip_address="")
        with pytest.raises(ValidationError):
            to_cluster_nodes({"node1": vm}, _default_ssh_fn)


class TestSSHSettingsRepr:
    def test_repr_hides_key_passphrases(self):
        settings = SSHSettings(
            username="cephuser",
            private_key_password="pk-passphrase-123",
            bootstrap_key_password="bs-passphrase-456",
        )
        text = repr(settings)
        assert "pk-passphrase-123" not in text
        assert "bs-passphrase-456" not in text
        assert "cephuser" in text
