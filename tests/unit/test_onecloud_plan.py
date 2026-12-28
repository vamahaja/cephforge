"""Tests for cephforge.providers.onecloud.plan."""

import pytest

from cephforge.core.exceptions import ValidationError
from cephforge.providers.onecloud import plan
from cephforge.providers.onecloud.config import OnecloudConfig
from tests.unit.onecloud_fakes import make_cloud_cred, make_cluster, make_vm_conf


def config(custom=None, **cred):
    return OnecloudConfig.from_sources(make_cloud_cred(**cred), custom or {})


class TestGenerateVmName:
    def test_with_instances_name_and_run_id(self):
        assert plan.generate_vm_name("20DBDH", "node1", "hk") == "ci-hk-20DBDH-node1"

    def test_run_id_dropped_when_too_long(self):
        name = plan.generate_vm_name("20DBDH", "node12", "a-long-instance")
        assert name == "ci-a-long-instance-node12"
        assert len(name) <= plan.VM_NAME_MAX

    def test_run_id_only_when_the_name_is_too_long(self):
        name = plan.generate_vm_name("20DBDH", "node1", "x" * 40)
        assert name == "ci-20DBDH-node1"

    def test_without_instances_name(self):
        assert plan.generate_vm_name("20DBDH", "node3") == "ci-20DBDH-node3"

    def test_unsafe_characters_are_replaced(self):
        assert (
            plan.generate_vm_name("R1", "node1", "my_run.x") == "ci-my-run-x-R1-node1"
        )

    def test_last_resort_is_cut_to_the_limit(self):
        assert len(plan.generate_vm_name("R" * 40, "node1")) == plan.VM_NAME_MAX


class TestGenerateClusterName:
    def test_parts(self):
        assert plan.generate_cluster_name("ceph", "hk", "RUN1") == "ceph-hk-RUN1"

    def test_without_instances_name(self):
        assert plan.generate_cluster_name("ceph", None, "RUN1") == "ceph-RUN1"

    def test_is_cut(self):
        assert len(plan.generate_cluster_name("c" * 100, "i", "R")) == 64


class TestClusterNameMatches:
    @pytest.mark.parametrize(
        ("name", "env", "expected"),
        [
            ("ceph-inst-RUN1", "inst", True),
            ("ceph-inst-run2", "inst", True),
            ("ceph-RUN1", None, True),
            ("ceph-inst-other-RUN1", "inst", False),
            ("ceph-instance-RUN1", "inst", False),
            ("ceph-inst-", "inst", False),
            ("ceph-inst", "inst", False),
            ("other-inst-RUN1", "inst", False),
            ("ceph-inst-RUN1", None, False),
        ],
    )
    def test_matches(self, name, env, expected):
        assert plan.cluster_name_matches(name, "ceph", env) is expected

    def test_generated_names_match(self):
        name = plan.generate_cluster_name("ceph", "inst", "RUN1")
        assert plan.cluster_name_matches(name, "ceph", "inst")


class TestClusterSection:
    def test_wrapped_and_plain(self):
        cluster = make_cluster()
        assert plan.cluster_section({"ceph-cluster": cluster}) is cluster
        assert plan.cluster_section(cluster) is cluster

    def test_not_a_mapping(self):
        with pytest.raises(ValidationError):
            plan.cluster_section({"ceph-cluster": []})


class TestValidateVmConf:
    def test_values_from_the_vm_conf(self):
        deployment = plan.validate_vm_conf(make_vm_conf(), config(site=""))
        assert deployment == plan.Deployment(
            site="TUC",
            group_id=1,
            resources="medium",
            arch="x86_64",
            os_name="RHEL",
            project_id=808,
            vlan=2231,
            image_id=537,
            version="9.8",
        )

    def test_defaults(self):
        vm_conf = {"instance": {"create": {"os": "RHEL"}}}
        deployment = plan.validate_vm_conf(vm_conf, config(site=""))
        assert (deployment.site, deployment.group_id) == ("POK", 1)
        assert (deployment.resources, deployment.arch) == ("small", "x86_64")
        assert deployment.project_id is None and deployment.vlan is None
        assert deployment.image_id is None and deployment.version == ""

    def test_credentials_win_over_the_vm_conf(self):
        cfg = config(site="AUS", project_id=5, default_resources="large")
        deployment = plan.validate_vm_conf(make_vm_conf(), cfg)
        assert (deployment.site, deployment.project_id) == ("AUS", 5)
        assert deployment.resources == "large"

    def test_custom_config_wins_over_everything(self):
        cfg = config({"onecloud_site": "RCH", "onecloud_image_id": "9"}, site="AUS")
        deployment = plan.validate_vm_conf(make_vm_conf(), cfg)
        assert (deployment.site, deployment.image_id) == ("RCH", 9)

    def test_alternative_key_names(self):
        vm_conf = {
            "instance": {
                "create": {"imageID": 3, "project_id": 4, "group_id": 5, "vlan": 6}
            }
        }
        deployment = plan.validate_vm_conf(vm_conf, config(site=""))
        assert (deployment.image_id, deployment.project_id) == (3, 4)
        assert (deployment.group_id, deployment.vlan) == (5, 6)

    @pytest.mark.parametrize("vm_conf", [None, {}])
    def test_missing_vm_conf(self, vm_conf):
        with pytest.raises(ValidationError, match="required"):
            plan.validate_vm_conf(vm_conf, config())

    @pytest.mark.parametrize(
        "vm_conf", [{"instance": []}, {"instance": {}}, {"instance": {"create": {}}}]
    )
    def test_missing_sections(self, vm_conf):
        with pytest.raises(ValidationError):
            plan.validate_vm_conf(vm_conf, config())

    @pytest.mark.parametrize(
        "key,value",
        [
            ("image_id", "abc"),
            ("projectID", -1),
            ("groupID", True),
            ("VLAN", "x"),
            ("site", "T U C"),
            ("resources", "a b"),
            ("os", "r;m"),
        ],
    )
    def test_invalid_values(self, key, value):
        with pytest.raises(ValidationError):
            plan.validate_vm_conf(make_vm_conf(**{key: value}), config(site=""))

    def test_invalid_version(self):
        vm_conf = make_vm_conf()
        vm_conf["version_id"] = "9.8; rm"
        with pytest.raises(ValidationError, match="version_id"):
            plan.validate_vm_conf(vm_conf, config())


class TestBuildSpecs:
    def test_specs(self):
        specs = plan.build_specs(make_cluster(), "RUN1", "inst")
        assert [s.node_key for s in specs] == ["node1", "node2", "node3"]
        assert [s.vm_name for s in specs] == [
            "ci-inst-RUN1-node1",
            "ci-inst-RUN1-node2",
            "ci-inst-RUN1-node3",
        ]
        assert [s.node_id for s in specs] == ["node1", "node2", "node3"]
        assert [s.disk_sizes for s in specs] == [[], [20, 20], []]
        assert specs[0].roles == ["installer", "mon"]

    def test_nodes_in_numeric_order(self):
        cluster = {"nodes": {f"node{n}": {"role": "osd"} for n in (10, 2, 1)}}
        assert [s.node_key for s in plan.build_specs(cluster, "R", "i")] == [
            "node1",
            "node2",
            "node10",
        ]

    def test_node_without_role_is_pool(self):
        specs = plan.build_specs({"nodes": {"node1": {}}}, "R", "i")
        assert specs[0].roles.to_list() == ["pool"]

    def test_no_nodes(self):
        with pytest.raises(ValidationError, match="no nodes"):
            plan.build_specs({"name": "x"}, "R", "i")

    def test_node_not_a_mapping(self):
        with pytest.raises(ValidationError, match="node1"):
            plan.build_specs({"nodes": {"node1": "osd"}}, "R", "i")

    def test_disk_size_is_required_with_volumes(self):
        cluster = {"nodes": {"node1": {"role": "osd", "no-of-volumes": 2}}}
        with pytest.raises(ValidationError, match="disk-size"):
            plan.build_specs(cluster, "R", "i")

    @pytest.mark.parametrize(
        "key,value", [("no-of-volumes", 33), ("no-of-volumes", "x"), ("disk-size", -5)]
    )
    def test_invalid_volume_settings(self, key, value):
        node = {"role": "osd", "no-of-volumes": 1, "disk-size": 10}
        node[key] = value
        with pytest.raises(ValidationError):
            plan.build_specs({"nodes": {"node1": node}}, "R", "i")

    def test_windows_clients_get_no_disks(self):
        cluster = {
            "nodes": {
                "node1": {
                    "role": ["win-iscsi-clients"],
                    "no-of-volumes": 2,
                    "disk-size": 5,
                }
            }
        }
        assert plan.build_specs(cluster, "R", "i")[0].disk_sizes == []

    def test_repr_has_no_details(self):
        assert repr(plan.build_specs(make_cluster(), "R", "i")[0]) == "node node1"
