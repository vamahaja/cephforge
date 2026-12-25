"""Tests for discover_nodes of the providers and its shared helpers."""

import pytest

from cephforge.core.exceptions import NodeError, ValidationError
from cephforge.providers.common import (
    generate_node_name,
    parse_node_name,
    pick_run_nodes,
    select_run,
)
from cephforge.providers.ibmc.provider import IbmcProvider
from cephforge.providers.ocpvirt.node import VM_PLURAL
from cephforge.providers.ocpvirt.provider import OcpVirtProvider
from cephforge.providers.onecloud import OnecloudProvider
from cephforge.providers.onecloud.plan import cluster_run_id
from tests.unit.ibmc_fakes import (
    FakeIbmcApi,
    make_cloud_cred,
    make_config,
    make_waiter,
)
from tests.unit.ocpvirt_fakes import FakeKubeApi, make_poller
from tests.unit.ocpvirt_fakes import make_config as make_ocpvirt_config
from tests.unit.onecloud_fakes import FakeOnecloudApi
from tests.unit.onecloud_fakes import make_cloud_cred as make_onecloud_cred
from tests.unit.onecloud_fakes import make_waiter as make_onecloud_waiter


class TestParseNodeName:
    def test_round_trip_with_the_generator(self):
        name = generate_node_name("ceph", "my-env", "AB12CD", "node3", ["mon"])
        assert parse_node_name(name, "ceph-my-env-") == ("AB12CD", "node3")

    @pytest.mark.parametrize("role", ["installer", "pool"])
    def test_role_suffix_is_ignored(self, role):
        name = generate_node_name("ceph", "e", "RUN1", "node1", [role])
        assert parse_node_name(name, "ceph-e-") == ("RUN1", "node1")

    def test_without_env(self):
        assert parse_node_name("ceph-RUN1-node2", "ceph-") == ("RUN1", "node2")

    def test_is_case_insensitive_for_the_node(self):
        assert parse_node_name("ceph-RUN1-Node2", "ceph-") == ("RUN1", "node2")

    @pytest.mark.parametrize(
        "name",
        [
            "ceph-other-RUN1-node1",  # another env of the same cluster
            "ceph-RUN1-node1-extra",
            "ceph-RUN1",
            "ceph-RUN1-node",
            "other-RUN1-node1",
            "",
        ],
    )
    def test_names_of_other_systems_do_not_match(self, name):
        assert parse_node_name(name, "ceph-") is None


class TestSelectRun:
    def test_single_run(self):
        assert select_run(["RUN1", "RUN1"]) == "RUN1"

    def test_requested_run_is_case_insensitive(self):
        assert select_run(["AB12CD", "ZZ99ZZ"], "ab12cd") == "AB12CD"

    def test_no_systems(self):
        with pytest.raises(NodeError, match="No matching systems"):
            select_run([])

    def test_requested_run_not_found(self):
        with pytest.raises(NodeError, match="requested run id"):
            select_run(["RUN1"], "RUN2")

    def test_several_runs_need_a_run_id(self):
        with pytest.raises(ValidationError, match="RUN1, RUN2.*--run-id"):
            select_run(["RUN2", "RUN1"])


class TestPickRunNodes:
    RUNS = {"RUN1": {"node1": "a", "node2": "b"}, "RUN2": {"node1": "c"}}

    def test_returns_the_nodes_in_topology_order(self):
        run, nodes = pick_run_nodes(self.RUNS, ["node2", "node1"], "RUN1")
        assert run == "RUN1"
        assert list(nodes) == ["node2", "node1"]

    def test_missing_node(self):
        with pytest.raises(NodeError, match="RUN2 has no system for: node2"):
            pick_run_nodes(self.RUNS, ["node1", "node2"], "RUN2")


class TestClusterRunId:
    def test_run_id_of_a_cluster_name(self):
        assert cluster_run_id("ceph-inst-RUN1", "ceph", "inst") == "RUN1"
        assert cluster_run_id("ceph-RUN1", "ceph", None) == "RUN1"

    @pytest.mark.parametrize("name", ["ceph-inst-other-RUN1", "ceph-other-RUN1", ""])
    def test_other_clusters(self, name):
        assert cluster_run_id(name, "ceph", "inst") is None


# -- ocpvirt ------------------------------------------------------------


def _vm(name, volumes=()):
    templates = [{"metadata": {"name": f"{name}-root"}}] + [
        {"metadata": {"name": v}} for v in volumes
    ]
    return {
        "metadata": {"name": name},
        "spec": {"dataVolumeTemplates": templates},
    }


def _add_vm(api, name, ip, volumes=()):
    api.objects[(VM_PLURAL, "test-ns", name)] = _vm(name, volumes)
    api.objects[("virtualmachineinstances", "test-ns", name)] = {
        "status": {"interfaces": [{"ipAddress": ip}], "phase": "Running"}
    }


CLUSTER = {
    "ceph-cluster": {
        "name": "ceph",
        "nodes": {
            "node1": {"role": ["mon", "installer"]},
            "node2": {"role": ["osd"], "no-of-volumes": 2},
        },
    }
}


class TestOcpVirtDiscover:
    @pytest.fixture
    def api(self):
        api = FakeKubeApi()
        _add_vm(api, "ceph-env-RUN1-node1-installer", "192.0.2.1")
        _add_vm(
            api,
            "ceph-env-RUN1-node2",
            "192.0.2.2",
            volumes=("ceph-env-run1-node2-vol-0", "ceph-env-run1-node2-vol-1"),
        )
        return api

    @pytest.fixture
    def provider(self, api, tmp_path):
        conf_dir = tmp_path / "ocpvirt"
        conf_dir.mkdir()
        (conf_dir / "rdu3.yaml").write_text("{}")
        p = OcpVirtProvider(
            {},
            {"ocpvirt_namespace": "rdu3"},
            conf_dir=conf_dir,
            api=api,
            poller=make_poller(),
        )
        p._config = make_ocpvirt_config(namespace="test-ns")
        return p

    def test_finds_the_nodes_of_the_run(self, provider):
        run, nodes = provider.discover_nodes(CLUSTER, "env", {}, None)
        assert run == "RUN1"
        assert list(nodes) == ["node1", "node2"]
        assert nodes["node1"].ip_address == "192.0.2.1"
        assert nodes["node1"].id == "node1"
        assert "installer" in nodes["node1"].role
        assert nodes["node2"].no_of_volumes == 2

    def test_nothing_is_created_or_deleted(self, provider, api):
        provider.discover_nodes(CLUSTER, "env", {}, None)
        assert {op for op, _ in api.calls} <= {"get", "list"}

    def test_other_env_is_not_matched(self, provider, api):
        _add_vm(api, "ceph-env-other-RUN9-node1", "192.0.2.9")
        run, _ = provider.discover_nodes(CLUSTER, "env", {}, None)
        assert run == "RUN1"

    def test_several_runs_need_a_run_id(self, provider, api):
        _add_vm(api, "ceph-env-RUN2-node1-installer", "192.0.2.5")
        _add_vm(api, "ceph-env-RUN2-node2", "192.0.2.6")
        with pytest.raises(ValidationError, match="RUN1, RUN2"):
            provider.discover_nodes(CLUSTER, "env", {}, None)
        run, nodes = provider.discover_nodes(CLUSTER, "env", {}, "RUN2")
        assert run == "RUN2"
        assert nodes["node1"].ip_address == "192.0.2.5"

    def test_missing_node(self, provider, api):
        del api.objects[(VM_PLURAL, "test-ns", "ceph-env-RUN1-node2")]
        with pytest.raises(NodeError, match="no system for: node2"):
            provider.discover_nodes(CLUSTER, "env", {}, None)

    def test_no_systems(self, provider):
        with pytest.raises(NodeError, match="No matching systems"):
            provider.discover_nodes(CLUSTER, "nothing", {}, None)

    def test_topology_without_nodes(self, provider):
        with pytest.raises(ValidationError, match="no nodes"):
            provider.discover_nodes({"ceph-cluster": {"name": "ceph"}}, "env", {}, None)


# -- ibmc ---------------------------------------------------------------


def _add_instance(api, name, number, volumes=0):
    attachments = [{"type": "boot", "volume": {"name": f"{name}-boot"}}] + [
        {"type": "data", "volume": {"name": f"{name}-data-{i}"}} for i in range(volumes)
    ]
    api.instances[f"vsi-{number}"] = {
        "id": f"vsi-{number}",
        "name": name,
        "status": "running",
        "vpc": {"id": "vpc-1", "name": "test-vpc"},
        "primary_network_interface": {
            "id": f"nic-{number}",
            "subnet": {"id": "id-sn"},
            "primary_ip": {"address": f"10.0.0.{number}"},
        },
        "volume_attachments": attachments,
    }


class TestIbmcDiscover:
    @pytest.fixture
    def api(self):
        api = FakeIbmcApi()
        _add_instance(api, "ceph-env-RUN1-node1-installer", 1)
        _add_instance(api, "ceph-env-RUN1-node2", 2, volumes=2)
        return api

    @pytest.fixture
    def provider(self, api, tmp_path):
        conf_dir = tmp_path / "ibmc"
        conf_dir.mkdir()
        (conf_dir / "test-vpc.yaml").write_text("{}")
        p = IbmcProvider(
            make_cloud_cred(),
            {"ibmc_vpc": "test-vpc"},
            conf_dir=conf_dir,
            api=api,
            waiter=make_waiter(),
            resolve_hostname=lambda ip: None,
        )
        p._config = make_config()
        return p

    def test_finds_the_nodes_of_the_run(self, provider):
        run, nodes = provider.discover_nodes(CLUSTER, "env", {}, None)
        assert run == "RUN1"
        assert list(nodes) == ["node1", "node2"]
        assert nodes["node1"].ip_address == "10.0.0.1"
        assert "installer" in nodes["node1"].role
        assert nodes["node2"].no_of_volumes == 2

    def test_nothing_is_created_or_deleted(self, provider, api):
        provider.discover_nodes(CLUSTER, "env", {}, None)
        assert api.deleted == []
        assert api.prototypes == []
        assert not [c for c in api.calls if c.startswith(("create", "delete"))]

    def test_instances_of_another_vpc_are_ignored(self, provider, api):
        _add_instance(api, "ceph-env-RUN7-node1-installer", 7)
        api.instances["vsi-7"]["vpc"] = {"id": "vpc-x", "name": "other"}
        run, _ = provider.discover_nodes(CLUSTER, "env", {}, None)
        assert run == "RUN1"

    def test_several_runs_need_a_run_id(self, provider, api):
        _add_instance(api, "ceph-env-RUN2-node1-installer", 5)
        _add_instance(api, "ceph-env-RUN2-node2", 6)
        with pytest.raises(ValidationError, match="RUN1, RUN2"):
            provider.discover_nodes(CLUSTER, "env", {}, None)
        run, nodes = provider.discover_nodes(CLUSTER, "env", {}, "run2")
        assert run == "RUN2"
        assert nodes["node2"].ip_address == "10.0.0.6"

    def test_missing_node(self, provider, api):
        del api.instances["vsi-2"]
        with pytest.raises(NodeError, match="no system for: node2"):
            provider.discover_nodes(CLUSTER, "env", {}, None)

    def test_topology_without_nodes(self, provider):
        with pytest.raises(ValidationError, match="no nodes"):
            provider.discover_nodes({"ceph-cluster": {"name": "ceph"}}, "env", {}, None)


# -- onecloud -----------------------------------------------------------


class TestOnecloudDiscover:
    @pytest.fixture
    def api(self):
        fake = FakeOnecloudApi()
        fake.add_cluster(7, "ceph-env-RUN1", ["ci-env-RUN1-node2", "ci-env-RUN1-node1"])
        fake.add_cluster(8, "ceph-other-RUN2", ["ci-other-RUN2-node1"])
        return fake

    @pytest.fixture
    def provider(self, api):
        return OnecloudProvider(
            make_onecloud_cred(), {}, api=api, waiter=make_onecloud_waiter()
        )

    def test_finds_the_nodes_of_the_run(self, provider):
        run, nodes = provider.discover_nodes(CLUSTER, "env", {}, None)
        assert run == "RUN1"
        assert list(nodes) == ["node1", "node2"]
        assert nodes["node1"].vmname == "ci-env-RUN1-node1"
        assert nodes["node1"].id == "node1"
        assert "installer" in nodes["node1"].role

    def test_nothing_is_created_or_deleted(self, provider, api):
        provider.discover_nodes(CLUSTER, "env", {}, None)
        assert api.deleted == []
        assert api.deleted_clusters == []
        assert not [c for c in api.calls if c[0].startswith(("create", "delete"))]

    def test_several_runs_need_a_run_id(self, provider, api):
        api.add_cluster(9, "ceph-env-RUN3", ["ci-env-RUN3-node1", "ci-env-RUN3-node2"])
        with pytest.raises(ValidationError, match="RUN1, RUN3"):
            provider.discover_nodes(CLUSTER, "env", {}, None)
        run, nodes = provider.discover_nodes(CLUSTER, "env", {}, "RUN3")
        assert run == "RUN3"
        assert nodes["node2"].vmname == "ci-env-RUN3-node2"

    def test_missing_node(self, provider, api):
        api.add_cluster(9, "ceph-env-RUN3", ["ci-env-RUN3-node1"])
        with pytest.raises(NodeError, match="RUN3 has no system for: node2"):
            provider.discover_nodes(CLUSTER, "env", {}, "RUN3")

    def test_deleted_vms_are_ignored(self, provider, api):
        for vm in api._vms.values():
            vm["state"] = "deleted"
        with pytest.raises(NodeError, match="No matching systems"):
            provider.discover_nodes(CLUSTER, "env", {}, None)

    def test_no_systems(self, provider):
        with pytest.raises(NodeError, match="No matching systems"):
            provider.discover_nodes(CLUSTER, "nothing", {}, None)

    def test_topology_without_nodes(self, provider):
        with pytest.raises(ValidationError, match="no nodes"):
            provider.discover_nodes({"ceph-cluster": {"name": "ceph"}}, "env", {}, None)
