"""Tests for cephforge.providers.ibmc.plan (VM configuration and cluster-conf)."""

import pytest

from cephforge.core.exceptions import ValidationError
from cephforge.providers.ibmc.config import IbmcPlatform
from cephforge.providers.ibmc.plan import (
    build_specs,
    cluster_section,
    node_keys,
    validate_vm_conf,
)
from tests.unit.ibmc_fakes import (
    FAKE_CLOUD_DATA,
    make_cluster,
    make_config,
    make_platform,
    make_vm_conf,
)


def config_with(platform=None, **overrides):
    values = {}
    if platform is not None:
        values["platform"] = IbmcPlatform.from_mapping(platform)
    values.update(overrides)
    return make_config(**values)


def specs_for(nodes, config=None, vm_conf=None, run_id="RUN1", instances_name="inst"):
    config = config or make_config()
    cluster = cluster_section(make_cluster(**nodes))
    params = validate_vm_conf(vm_conf or make_vm_conf(), cluster, config)
    return build_specs(cluster, params, config, run_id, instances_name)


class TestClusterSection:
    def test_unwraps(self):
        assert cluster_section({"ceph-cluster": {"name": "c"}}) == {"name": "c"}

    def test_accepts_bare_section(self):
        assert cluster_section({"name": "c"}) == {"name": "c"}

    def test_rejects_non_mapping(self):
        with pytest.raises(ValidationError):
            cluster_section({"ceph-cluster": ["x"]})


class TestNodeKeys:
    def test_numeric_order_beyond_99(self):
        cluster = {
            "name": "c",
            "nodes": {"node2": {}, "node10": {}, "node101": {}, "node1": {}},
        }
        assert node_keys(cluster) == ["node1", "node2", "node10", "node101"]

    def test_ignores_other_keys(self):
        cluster = {
            "name": "c",
            "nodes": {"node1": {}, "node": {}, "nodeX": {}, "extra": {}},
        }
        assert node_keys(cluster) == ["node1"]


class TestValidateVmConf:
    def run(self, vm_conf, cluster=None, config=None):
        return validate_vm_conf(vm_conf, cluster or {}, config or make_config())

    def test_basic(self):
        params = self.run(make_vm_conf())
        assert params.image_name == "rhel-9"
        assert params.cloud_data == FAKE_CLOUD_DATA

    def test_cloud_data_not_in_repr(self):
        assert "FAKEKEYDATA" not in repr(self.run(make_vm_conf()))

    @pytest.mark.parametrize("vm_conf", [None, {}, {"instance": []}])
    def test_missing_vm_conf(self, vm_conf):
        with pytest.raises(ValidationError):
            self.run(vm_conf)

    def test_missing_create_section(self):
        with pytest.raises(ValidationError, match="create"):
            self.run({"instance": {"setup": "x"}})

    def test_missing_image(self):
        with pytest.raises(ValidationError, match="image-name"):
            self.run({"instance": {"create": {"profile": "bx2-2x8"}}})

    def test_cluster_image_wins(self):
        params = self.run(make_vm_conf(), {"image-name": "rhel-10"})
        assert params.image_name == "rhel-10"

    def test_cluster_image_per_cloud_mapping(self):
        params = self.run(
            make_vm_conf(), {"image-name": {"ibmc": "rhel-10", "ocpvirt": "x"}}
        )
        assert params.image_name == "rhel-10"

    def test_cluster_image_mapping_without_ibmc_falls_back(self):
        params = self.run(make_vm_conf(), {"image-name": {"ocpvirt": "x"}})
        assert params.image_name == "rhel-9"

    def test_bad_image_name(self):
        with pytest.raises(ValidationError):
            self.run(make_vm_conf(**{"image-name": "rhel 9; rm"}))

    def test_platform_values_win_so_vm_conf_not_required(self):
        params = self.run(make_vm_conf())
        assert params.key_name == ""
        assert params.security_group == ""

    def test_requires_key_without_platform_value(self):
        config = config_with(make_platform(private_key=""))
        with pytest.raises(ValidationError, match="private_key"):
            self.run(make_vm_conf(), config=config)

    def test_vm_conf_fallbacks(self):
        config = config_with(
            make_platform(private_key="", security_group="", networks={}, profile=""),
            profile="",
        )
        params = self.run(
            make_vm_conf(
                private_key="inv-key",
                group_access="inv-sg",
                network_name="inv-net",
                profile="inv-profile",
            ),
            config=config,
        )
        assert (params.key_name, params.security_group) == ("inv-key", "inv-sg")
        assert (params.subnet_name, params.profile) == ("inv-net", "inv-profile")

    def test_requires_security_group(self):
        config = config_with(make_platform(security_group=""))
        with pytest.raises(ValidationError, match="group_access"):
            self.run(make_vm_conf(), config=config)

    def test_requires_profile(self):
        config = config_with(make_platform(profile=""), profile="")
        with pytest.raises(ValidationError, match="profile"):
            self.run(make_vm_conf(), config=config)

    def test_requires_subnet(self):
        config = config_with(make_platform(networks={}))
        with pytest.raises(ValidationError, match="network_name"):
            self.run(make_vm_conf(), config=config)


class TestBuildSpecs:
    def test_default_layout(self):
        specs = specs_for(
            {
                "node1": {"role": ["mon", "installer"], "id": "n1"},
                "node2": {"role": ["osd"], "no-of-volumes": 2, "disk-size": 20},
            }
        )
        first, second = specs
        assert [s.node_key for s in specs] == ["node1", "node2"]
        assert first.node_id == "n1"
        assert second.node_id == "node2"
        assert first.node_name == "ceph-inst-RUN1-node1-installer"
        assert second.node_name == "ceph-inst-RUN1-node2"
        assert (first.zone, first.subnet_name) == ("test-1", "sn-1")
        assert first.profile == "bx2-2x8"
        assert first.image_name == "rhel-9"
        assert first.key_name == "test-key"
        assert first.security_group == "test-sg"
        assert first.no_of_volumes == 0 and first.disk_size == 0
        assert second.no_of_volumes == 2 and second.disk_size == 20
        assert first.cloud_data == FAKE_CLOUD_DATA

    def test_name_without_instances_name(self):
        specs = specs_for({"node1": {"role": ["mon"]}}, instances_name=None)
        assert specs[0].node_name == "ceph-RUN1-node1"

    def test_pool_role_suffix(self):
        specs = specs_for({"node1": {"role": []}})
        assert specs[0].node_name.endswith("-pool")

    def test_spec_repr_has_no_cloud_data(self):
        spec = specs_for({"node1": {"role": ["mon"]}})[0]
        assert "FAKEKEYDATA" not in repr(spec)
        assert repr(spec) == "node node1"

    def test_node_cloud_data_overrides_vm_conf(self):
        spec = specs_for({"node1": {"role": ["mon"], "cloud-data": "#cloud-config\n"}})[
            0
        ]
        assert spec.cloud_data == "#cloud-config\n"

    def test_node_image_mapping(self):
        spec = specs_for(
            {"node1": {"role": ["mon"], "image-name": {"ibmc": "rhel-10"}}}
        )[0]
        assert spec.image_name == "rhel-10"

    def test_no_nodes(self):
        with pytest.raises(ValidationError, match="no nodes"):
            specs_for({"extra": {}})

    def test_node_must_be_mapping(self):
        cluster = {"name": "c", "nodes": {"node1": "x"}}
        params = validate_vm_conf(make_vm_conf(), cluster, make_config())
        with pytest.raises(ValidationError, match="node1"):
            build_specs(cluster, params, make_config(), "R", None)

    def catalog_config(self):
        return config_with(
            make_platform(
                subnet_catalog={
                    "test-2": {"ceph": ["r1", "r2", "r3"]},
                    "test-3": {"ceph": ["q1", "q2", "q3"]},
                },
                zone_aliases={"zone-2": "test-2", "zone-3": "test-3"},
            )
        )

    def test_affinity_and_round_robin(self):
        specs = specs_for(
            {
                "node1": {"role": ["mon"]},
                "node2": {"role": ["osd"], "location": "test-2"},
                "node3": {"role": ["osd"], "location": "test-3"},
                "node4": {"role": ["osd"], "location": "test-2"},
                "node5": {"role": ["client"]},
            },
            config=self.catalog_config(),
        )
        by_key = {s.node_key: s for s in specs}
        for key in ("node1", "node5"):
            assert (by_key[key].zone, by_key[key].subnet_name) == ("test-1", "sn-1")
        assert (by_key["node2"].zone, by_key["node2"].subnet_name) == ("test-2", "r2")
        assert (by_key["node3"].zone, by_key["node3"].subnet_name) == ("test-3", "q3")
        assert (by_key["node4"].zone, by_key["node4"].subnet_name) == ("test-2", "r1")

    def test_per_cloud_location_and_alias(self):
        specs = specs_for(
            {
                "node1": {"role": ["mon"]},
                "node2": {"role": ["osd"], "location": {"ibmc": "zone-2"}},
            },
            config=self.catalog_config(),
        )
        assert (specs[1].zone, specs[1].subnet_name) == ("test-2", "r2")

    def test_location_for_other_cloud_ignored(self):
        specs = specs_for(
            {"node1": {"role": ["mon"], "location": {"openstack": "dc-a"}}}
        )
        assert (specs[0].zone, specs[0].subnet_name) == ("test-1", "sn-1")

    def test_unknown_location(self):
        with pytest.raises(ValidationError, match="test-9"):
            specs_for(
                {"node1": {"role": ["mon"], "location": "test-9"}},
                config=self.catalog_config(),
            )

    def test_unknown_alias(self):
        with pytest.raises(ValidationError, match="zone-9"):
            specs_for(
                {"node1": {"role": ["mon"], "location": {"ibmc": "zone-9"}}},
                config=self.catalog_config(),
            )

    def test_location_without_subnet(self):
        config = config_with(make_platform(networks={}), zone="test-1")
        with pytest.raises(ValidationError, match="No subnet found"):
            specs_for(
                {"node1": {"role": ["osd"], "location": "test-2"}},
                config=config,
                vm_conf=make_vm_conf(network_name="inv-net"),
            )

    def test_vm_conf_subnet_used_without_platform_network(self):
        config = config_with(make_platform(networks={}))
        specs = specs_for(
            {"node1": {"role": ["mon"]}},
            config=config,
            vm_conf=make_vm_conf(network_name="inv-net"),
        )
        assert specs[0].subnet_name == "inv-net"

    def test_plain_flavor_overrides_profile(self):
        specs = specs_for(
            {
                "node1": {"role": ["mon"], "flavor": "bx2-16x64"},
                "node2": {"role": ["osd"]},
            }
        )
        assert specs[0].profile == "bx2-16x64"
        assert specs[1].profile == "bx2-2x8"

    def test_per_cloud_flavor(self):
        specs = specs_for(
            {
                "node1": {
                    "role": ["mon"],
                    "flavor": {"ibmc": "bx2-16x64", "openstack": "m1.large"},
                },
                "node2": {"role": ["osd"], "flavor": {"openstack": "m1.large"}},
            }
        )
        assert specs[0].profile == "bx2-16x64"
        assert specs[1].profile == "bx2-2x8"

    def test_cli_profile_wins_over_flavor(self):
        config = make_config(profile="cx2-4x8", profile_from_cli=True)
        specs = specs_for(
            {"node1": {"role": ["mon"], "flavor": "bx2-16x64"}}, config=config
        )
        assert specs[0].profile == "cx2-4x8"

    def test_bad_flavor(self):
        with pytest.raises(ValidationError):
            specs_for({"node1": {"role": ["mon"], "flavor": "a b"}})

    @pytest.mark.parametrize(
        "node",
        [
            {"no-of-volumes": 2},
            {"no-of-volumes": 2, "disk-size": 0},
            {"no-of-volumes": 2, "disk-size": "big"},
            {"no-of-volumes": -1, "disk-size": 5},
            {"no-of-volumes": "x", "disk-size": 5},
            {"no-of-volumes": 99, "disk-size": 5},
            {"no-of-volumes": 1, "disk-size": 10**9},
        ],
    )
    def test_invalid_volume_settings(self, node):
        with pytest.raises(ValidationError):
            specs_for({"node1": dict(node, role=["osd"])})

    def test_disk_size_ignored_without_volumes(self):
        spec = specs_for({"node1": {"role": ["mon"], "disk-size": 50}})[0]
        assert spec.disk_size == 0
