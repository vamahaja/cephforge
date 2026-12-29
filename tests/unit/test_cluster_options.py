"""Tests for cephforge.cluster.options."""

import pytest

from cephforge.cluster import options as o
from cephforge.core.exceptions import ValidationError
from tests.unit.cluster_fakes import make_cluster

FSID = "11111111-2222-3333-4444-555555555555"


class TestParseCustomOptions:
    def test_empty(self):
        custom = o.parse_custom_options({})
        assert custom.skip_dashboard is None
        assert custom.cluster_network is None
        assert custom.image_overrides == {}

    def test_all_values(self):
        custom = o.parse_custom_options(
            {
                "skip_dashboard": "true",
                "skip_monitoring_stack": "no",
                "orphan_initial_daemons": "1",
                "ssl_dashboard_port": "8444",
                "fsid": FSID.upper(),
                "initial_dashboard_user": "qe.admin",
                "initial_dashboard_password": "pw-value",
                "cluster_network": "10.1.2.3/24",
                "bootstrap_registry": "registry.invalid:5000",
                "grafana_image": "registry.invalid/grafana:1",
            }
        )
        assert custom.skip_dashboard is True
        assert custom.skip_monitoring_stack is False
        assert custom.orphan_initial_daemons is True
        assert custom.ssl_dashboard_port == 8444
        assert custom.fsid == FSID
        assert custom.initial_dashboard_user == "qe.admin"
        assert custom.cluster_network == "10.1.2.0/24"
        assert custom.bootstrap_registry == "registry.invalid:5000"
        assert custom.image_overrides == {"grafana": "registry.invalid/grafana:1"}

    def test_password_is_not_in_the_repr(self):
        custom = o.parse_custom_options({"initial_dashboard_password": "pw-value"})
        assert "pw-value" not in repr(custom)

    @pytest.mark.parametrize(
        "key, value",
        [
            ("skip_dashboard", "maybe"),
            ("ssl_dashboard_port", "0"),
            ("ssl_dashboard_port", "70000"),
            ("ssl_dashboard_port", "80a"),
            ("fsid", "not-a-uuid"),
            ("initial_dashboard_user", "bad user;"),
            ("initial_dashboard_password", ""),
            ("initial_dashboard_password", "a\nb"),
            ("initial_dashboard_password", "x" * 257),
            ("cluster_network", "10.0.0.0/99"),
            ("bootstrap_registry", "bad host"),
            ("bootstrap_registry", "registry.invalid:0"),
            ("bootstrap_registry", "registry.invalid:99999"),
            ("grafana_image", "img; rm"),
        ],
    )
    def test_invalid_values_are_rejected_and_not_echoed(self, key, value):
        with pytest.raises(ValidationError) as exc:
            o.parse_custom_options({key: value})
        message = str(exc.value)
        assert key in message or "-c" in message
        assert value not in message or value == ""

    def test_fsid_needs_a_single_cluster(self):
        with pytest.raises(ValidationError, match="several clusters"):
            o.parse_custom_options({"fsid": FSID}, cluster_count=2)


class TestCheckTopology:
    def entry(self, **kw):
        values = {
            "name": "ceph",
            "nodes": {"node1": {"role": ["mon"]}, "node2": {"role": "osd"}},
        }
        values.update(kw)
        return values

    def test_valid(self):
        o.check_topology_for_deploy([self.entry()])
        o.check_topology_for_deploy([self.entry(ceph={"deployment-tool": "cephadm"})])

    def test_installer_key_is_enough(self):
        entry = self.entry(
            nodes={"node1": {"role": ["osd"]}},
            ceph={"bootstrap": {"installer": "node1"}},
        )
        o.check_topology_for_deploy([entry])

    def test_other_deployment_tool(self):
        with pytest.raises(ValidationError, match="cephadm"):
            o.check_topology_for_deploy(
                [self.entry(ceph={"deployment-tool": "ansible"})]
            )

    @pytest.mark.parametrize(
        "bootstrap",
        [
            {"installer": "node1", "mon-ip": "node2"},
            {"mon-ip": "node2"},
        ],
    )
    def test_mon_ip_must_be_the_installer(self, bootstrap):
        entry = self.entry(
            nodes={"node1": {"role": ["installer"]}, "node2": {"role": ["mon"]}},
            ceph={"bootstrap": bootstrap},
        )
        with pytest.raises(ValidationError, match="mon-ip"):
            o.check_topology_for_deploy([entry])

    def test_mon_ip_may_name_the_default_installer(self):
        entry = self.entry(
            nodes={"node1": {"role": ["mon"]}, "node2": {"role": ["installer"]}},
            ceph={"bootstrap": {"mon-ip": "node2"}},
        )
        o.check_topology_for_deploy([entry])

    def test_no_installer_or_mon(self):
        with pytest.raises(ValidationError, match="no node with the role"):
            o.check_topology_for_deploy([self.entry(nodes={"node1": {"role": "osd"}})])


class TestResolveInstaller:
    def test_explicit_key(self):
        assert o.resolve_installer(make_cluster(), "node3").id == "node3"

    def test_unknown_key(self):
        with pytest.raises(ValidationError, match="does not exist"):
            o.resolve_installer(make_cluster(), "node9")

    def test_installer_role_before_mon(self):
        cluster = make_cluster(layout={"n1": ["mon"], "n2": ["installer"]})
        assert o.resolve_installer(cluster, None).id == "n2"

    def test_first_mon(self):
        cluster = make_cluster(layout={"n1": ["osd"], "n2": ["mon"], "n3": ["mon"]})
        assert o.resolve_installer(cluster, None).id == "n2"

    def test_no_candidate(self):
        with pytest.raises(ValidationError, match="no node with the role"):
            o.resolve_installer(make_cluster(layout={"n1": ["osd"]}), None)


class TestBootstrapOptions:
    def test_defaults(self):
        cluster = make_cluster()
        opts = o.bootstrap_options(cluster, {"name": "ceph"}, o.CustomOptions())
        assert opts.installer.id == "node1"
        assert opts.mon_ip_node is opts.installer
        assert opts.skip_dashboard is False
        assert opts.fsid is None and opts.cluster_network is None
        assert opts.settings == () and opts.bootstrap_config == {}

    def test_topology_values(self):
        entry = {
            "ceph": {
                "bootstrap": {
                    "installer": "node2",
                    "mon-ip": "node2",
                    "skip-monitoring-stack": True,
                    "ssl-dashboard-port": 9000,
                    "initial-dashboard-user": "qe",
                    "fsid": FSID,
                    "config": {"global": {"osd_pool_default_size": 2, "flag": True}},
                },
                "config": [
                    {"who": "mon", "name": "mon_allow_pool_delete", "value": True}
                ],
            }
        }
        opts = o.bootstrap_options(make_cluster(), entry, o.CustomOptions())
        assert opts.installer.id == "node2" and opts.mon_ip_node.id == "node2"
        assert opts.skip_monitoring_stack is True
        assert opts.ssl_dashboard_port == 9000
        assert opts.initial_dashboard_user == "qe"
        assert opts.fsid == FSID
        assert opts.bootstrap_config == {
            "global": {"osd_pool_default_size": "2", "flag": "true"}
        }
        assert opts.settings == (o.CephSetting("mon", "mon_allow_pool_delete", "true"),)

    @pytest.mark.parametrize(
        "fsid",
        [FSID.upper(), FSID.replace("-", ""), "{" + FSID + "}"],
    )
    def test_topology_fsid_is_normalized(self, fsid):
        entry = {"ceph": {"bootstrap": {"fsid": fsid}}}
        opts = o.bootstrap_options(make_cluster(), entry, o.CustomOptions())
        assert opts.fsid == FSID

    def test_custom_values_win_over_the_topology(self):
        entry = {
            "ceph": {"bootstrap": {"skip-dashboard": True, "ssl-dashboard-port": 9000}}
        }
        custom = o.CustomOptions(
            skip_dashboard=False,
            ssl_dashboard_port=9100,
            initial_dashboard_password="pw",
            cluster_network="10.9.0.0/16",
            bootstrap_registry="registry.invalid",
            image_overrides={"grafana": "img"},
        )
        opts = o.bootstrap_options(make_cluster(), entry, custom)
        assert opts.skip_dashboard is False
        assert opts.ssl_dashboard_port == 9100
        assert opts.initial_dashboard_password == "pw"
        assert opts.cluster_network == "10.9.0.0/16"
        assert opts.bootstrap_registry == "registry.invalid"
        assert opts.image_overrides == {"grafana": "img"}
        assert "pw" not in repr(opts)
