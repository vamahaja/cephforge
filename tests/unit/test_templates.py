"""Tests for class-based template validation in cephforge.core.templates."""

import copy

import pytest

from cephforge.core.exceptions import ValidationError
from cephforge.core.templates import (
    CLUSTER_CONFIG_KIND,
    TOPOLOGY_API_VERSION_V1ALPHA1,
    TOPOLOGY_KIND,
    ClusterConfigValidator,
    TopologyValidator,
    validate_template,
)


def _valid_topology():
    return {
        "apiVersion": TOPOLOGY_API_VERSION_V1ALPHA1,
        "kind": TOPOLOGY_KIND,
        "metadata": {
            "name": "sample",
            "description": "Sample topology.",
            "labels": {"component": "minimal", "tier": "smoke"},
            "annotations": {"owner": "ceph-qe"},
            "providers": ["ibmc", "ocpvirt", "onecloud"],
        },
        "spec": {
            "defaults": {
                "ttl-hours": 8,
                "tags": {"managed-by": "cephforge"},
            },
            "ceph-cluster": [
                {
                    "name": "ceph",
                    "labels": {"cluster": "single"},
                    "ceph": {"deployment-tool": "cephadm"},
                    "nodes": {
                        "node1": {"role": ["_admin", "installer", "mon", "mgr"]},
                        "node2": {
                            "role": ["mon", "osd"],
                            "no-of-volumes": 3,
                            "disk-size": 20,
                        },
                    },
                }
            ],
        },
    }


def _valid_cluster_config():
    return {
        "apiVersion": TOPOLOGY_API_VERSION_V1ALPHA1,
        "kind": CLUSTER_CONFIG_KIND,
        "metadata": {
            "name": "my-run",
            "run-id": "AB12CD",
            "provider": "ocpvirt",
            "env": "my-run",
        },
        "spec": {
            "ceph-cluster": [
                {
                    "name": "ceph",
                    "networks": {"public": ["192.0.2.0/24"]},
                    "nodes": {
                        "node1": {
                            "hostname": "node1.example.invalid",
                            "ip": "192.0.2.5",
                            "role": ["mon", "mgr"],
                            "root-private-key": "/tmp/id_ed25519",
                            "volumes": ["/dev/vdb"],
                        }
                    },
                }
            ]
        },
    }


class TestValidateTemplate:
    def test_valid_topology_returns_topology_validator(self):
        validator = validate_template(_valid_topology(), expected_kind=TOPOLOGY_KIND)
        assert isinstance(validator, TopologyValidator)

    def test_valid_cluster_config_returns_cluster_config_validator(self):
        validator = validate_template(
            _valid_cluster_config(), expected_kind=CLUSTER_CONFIG_KIND
        )
        assert isinstance(validator, ClusterConfigValidator)

    def test_non_mapping_rejected(self):
        with pytest.raises(ValidationError, match="mapping"):
            validate_template([])

    def test_missing_api_version_rejected(self):
        doc = _valid_topology()
        del doc["apiVersion"]
        with pytest.raises(ValidationError, match="apiVersion"):
            validate_template(doc)

    def test_unsupported_api_version_rejected(self):
        doc = _valid_topology()
        doc["apiVersion"] = "cephforge.io/v99"
        with pytest.raises(ValidationError, match="Unsupported template"):
            validate_template(doc)

    def test_wrong_expected_kind_rejected(self):
        with pytest.raises(ValidationError, match="Unsupported kind"):
            validate_template(_valid_topology(), expected_kind=CLUSTER_CONFIG_KIND)

    def test_legacy_globals_rejected(self):
        legacy = {"globals": [{"ceph-cluster": {"name": "ceph"}}]}
        with pytest.raises(ValidationError, match="apiVersion"):
            validate_template(legacy, expected_kind=TOPOLOGY_KIND)


class TestTopologyValidator:
    def test_unknown_extra_keys_allowed(self):
        doc = _valid_topology()
        doc["metadata"]["custom-meta"] = "ok"
        doc["spec"]["test-execution"] = {"suite": "smoke"}
        doc["spec"]["ceph-cluster"][0]["nodes"]["node1"]["extra"] = 1
        validate_template(doc, expected_kind=TOPOLOGY_KIND)

    def test_missing_metadata_name_rejected(self):
        doc = _valid_topology()
        del doc["metadata"]["name"]
        with pytest.raises(ValidationError, match="metadata.name"):
            TopologyValidator(doc).validate()

    def test_invalid_metadata_description_rejected(self):
        doc = _valid_topology()
        doc["metadata"]["description"] = 123
        with pytest.raises(ValidationError, match="metadata.description"):
            TopologyValidator(doc).validate()

    def test_invalid_metadata_label_value_rejected(self):
        doc = _valid_topology()
        doc["metadata"]["labels"]["tier"] = 1
        with pytest.raises(ValidationError, match="metadata.labels.tier"):
            TopologyValidator(doc).validate()

    def test_unknown_provider_rejected(self):
        doc = _valid_topology()
        doc["metadata"]["providers"] = ["aws"]
        with pytest.raises(ValidationError, match="unsupported provider"):
            TopologyValidator(doc).validate()

    def test_empty_providers_rejected(self):
        doc = _valid_topology()
        doc["metadata"]["providers"] = []
        with pytest.raises(ValidationError, match="metadata.providers"):
            TopologyValidator(doc).validate()

    def test_validate_provider_supported(self):
        doc = _valid_topology()
        doc["metadata"]["providers"] = ["onecloud"]
        validator = TopologyValidator(doc)
        validator.validate_provider_supported("onecloud")
        with pytest.raises(ValidationError, match="not supported by this topology"):
            validator.validate_provider_supported("ibmc")

    @pytest.mark.parametrize("bad_ttl", [0, -1, True, "8"])
    def test_invalid_ttl_hours_rejected(self, bad_ttl):
        doc = _valid_topology()
        doc["spec"]["defaults"]["ttl-hours"] = bad_ttl
        with pytest.raises(ValidationError, match="ttl-hours"):
            TopologyValidator(doc).validate()

    def test_multisite_requires_unique_names(self):
        doc = _valid_topology()
        second = copy.deepcopy(doc["spec"]["ceph-cluster"][0])
        doc["spec"]["ceph-cluster"].append(second)
        with pytest.raises(ValidationError, match="more than once"):
            TopologyValidator(doc).validate()

    def test_multisite_requires_name(self):
        doc = _valid_topology()
        second = copy.deepcopy(doc["spec"]["ceph-cluster"][0])
        del second["name"]
        doc["spec"]["ceph-cluster"].append(second)
        with pytest.raises(ValidationError, match="multisite"):
            TopologyValidator(doc).validate()

    def test_non_node_n_key_rejected(self):
        doc = _valid_topology()
        doc["spec"]["ceph-cluster"][0]["nodes"]["worker1"] = {"role": ["client"]}
        with pytest.raises(ValidationError, match="nodeN"):
            TopologyValidator(doc).validate()

    def test_matching_node_id_allowed(self):
        doc = _valid_topology()
        doc["spec"]["ceph-cluster"][0]["nodes"]["node1"]["id"] = "node1"
        TopologyValidator(doc).validate()

    @pytest.mark.parametrize("bad_id", ["n1", "node2", "", 123])
    def test_mismatched_node_id_rejected(self, bad_id):
        doc = _valid_topology()
        doc["spec"]["ceph-cluster"][0]["nodes"]["node1"]["id"] = bad_id
        with pytest.raises(ValidationError, match="must match its node key"):
            TopologyValidator(doc).validate()

    def test_invalid_node_role_rejected(self):
        doc = _valid_topology()
        doc["spec"]["ceph-cluster"][0]["nodes"]["node1"]["role"] = [123]
        with pytest.raises(ValidationError, match="role"):
            TopologyValidator(doc).validate()

    @pytest.mark.parametrize("bad_count", [-1, True, "3"])
    def test_invalid_no_of_volumes_rejected(self, bad_count):
        doc = _valid_topology()
        doc["spec"]["ceph-cluster"][0]["nodes"]["node2"]["no-of-volumes"] = bad_count
        with pytest.raises(ValidationError, match="no-of-volumes"):
            TopologyValidator(doc).validate()


class TestClusterConfigValidator:
    def test_missing_run_id_rejected(self):
        doc = _valid_cluster_config()
        del doc["metadata"]["run-id"]
        with pytest.raises(ValidationError, match="metadata.run-id"):
            ClusterConfigValidator(doc).validate()

    def test_unknown_provider_rejected(self):
        doc = _valid_cluster_config()
        doc["metadata"]["provider"] = "gcp"
        with pytest.raises(ValidationError, match="metadata.provider"):
            ClusterConfigValidator(doc).validate()

    def test_missing_networks_public_rejected(self):
        doc = _valid_cluster_config()
        del doc["spec"]["ceph-cluster"][0]["networks"]["public"]
        with pytest.raises(ValidationError, match="networks.public"):
            ClusterConfigValidator(doc).validate()

    def test_missing_root_private_key_rejected(self):
        doc = _valid_cluster_config()
        del doc["spec"]["ceph-cluster"][0]["nodes"]["node1"]["root-private-key"]
        with pytest.raises(ValidationError, match="root-private-key"):
            ClusterConfigValidator(doc).validate()

    def test_invalid_volumes_rejected(self):
        doc = _valid_cluster_config()
        doc["spec"]["ceph-cluster"][0]["nodes"]["node1"]["volumes"] = [42]
        with pytest.raises(ValidationError, match="volumes"):
            ClusterConfigValidator(doc).validate()


class TestCephBootstrapSection:
    def _doc(self, **ceph):
        doc = _valid_topology()
        doc["spec"]["ceph-cluster"][0]["ceph"].update(ceph)
        return doc

    def test_valid_section(self):
        doc = self._doc(
            bootstrap={
                "installer": "node1",
                "mon-ip": "node2",
                "fsid": "11111111-2222-3333-4444-555555555555",
                "skip-dashboard": False,
                "skip-monitoring-stack": True,
                "orphan-initial-daemons": False,
                "ssl-dashboard-port": 8443,
                "initial-dashboard-user": "qe.admin",
                "config": {"global": {"osd_pool_default_size": 2, "flag": True}},
            },
            config=[{"who": "mon", "name": "mon_allow_pool_delete", "value": True}],
        )
        TopologyValidator(doc).validate()

    @pytest.mark.parametrize(
        "bootstrap, message",
        [
            ({"image": "x"}, "unknown key 'image'"),
            ({"installer": "bogus"}, "node key"),
            ({"installer": "node9"}, "unknown node"),
            ({"mon-ip": 1}, "node key"),
            ({"fsid": "nope"}, "UUID"),
            ({"skip-dashboard": "yes"}, "true or false"),
            ({"ssl-dashboard-port": 0}, "1 to 65535"),
            ({"ssl-dashboard-port": True}, "1 to 65535"),
            ({"ssl-dashboard-port": "8443"}, "1 to 65535"),
            ({"initial-dashboard-user": "bad user"}, "initial-dashboard-user"),
            ({"config": {"global": {"a b": 1}}}, "must consist of"),
            ({"config": {"global": {"a": "x\ny"}}}, "single-line"),
            ({"config": {"global": "x"}}, "mapping"),
        ],
    )
    def test_invalid_bootstrap(self, bootstrap, message):
        with pytest.raises(ValidationError, match=message):
            TopologyValidator(self._doc(bootstrap=bootstrap)).validate()

    @pytest.mark.parametrize(
        "bootstrap",
        [
            {"initial-dashboard-password": "x"},
            {"cluster-network": "10.0.0.0/24"},
            {"registry": "r.invalid"},
        ],
    )
    def test_nothing_secret_or_platform_specific_is_accepted(self, bootstrap):
        with pytest.raises(ValidationError, match="unknown key"):
            TopologyValidator(self._doc(bootstrap=bootstrap)).validate()

    @pytest.mark.parametrize(
        "config, message",
        [
            ([], "non-empty"),
            ({"who": "mon"}, "list"),
            ([{"who": "mon", "name": "a"}], "exactly: who, name, value"),
            ([{"who": "mon", "name": "a", "value": 1, "x": 1}], "exactly"),
            ([{"who": "m n", "name": "a", "value": 1}], "who"),
            ([{"who": "mon", "name": "a", "value": ""}], "value"),
        ],
    )
    def test_invalid_config(self, config, message):
        with pytest.raises(ValidationError, match=message):
            TopologyValidator(self._doc(config=config)).validate()
