"""Tests for cephforge.providers.ocpvirt.sizing."""

import pytest

from cephforge.core.exceptions import NodeError, ProviderError, ValidationError
from cephforge.providers.ocpvirt.api import KubeApiError
from cephforge.providers.ocpvirt.config import OcpVirtCustomConfig
from cephforge.providers.ocpvirt.quota import QuotaChecker
from cephforge.providers.ocpvirt.sizing import (
    apply_vm_profile,
    list_instancetypes,
    node_entries,
    resolve_instancetype,
    validate_node_params,
    validate_vm_conf,
)
from tests.unit.ocpvirt_fakes import FakeKubeApi, instancetype, limit_range, make_config

VM_CONF = {
    "instance": {
        "create": {"image-name": "datasource://rhel9"},
        "setup": "#cloud-config\n",
    }
}


class TestValidateVmConf:
    def test_ok(self):
        params = validate_vm_conf(VM_CONF, {}, make_config())
        assert params.image_name == "datasource://os-images/rhel9"
        assert params.cloud_data == "#cloud-config\n"

    def test_cluster_image_wins(self):
        params = validate_vm_conf(
            VM_CONF, {"image-name": "datasource://ns/other"}, make_config()
        )
        assert params.image_name == "datasource://ns/other"

    def test_cluster_image_mapping(self):
        params = validate_vm_conf(
            VM_CONF,
            {"image-name": {"ocpvirt": "https://h/i", "ibmc": "x"}},
            make_config(),
        )
        assert params.image_name == "https://h/i"

    @pytest.mark.parametrize("vm_conf", [None, {}])
    def test_vm_conf_required(self, vm_conf):
        with pytest.raises(ValidationError, match="VM configuration"):
            validate_vm_conf(vm_conf, {}, make_config())

    @pytest.mark.parametrize(
        "vm_conf", [{"instance": {}}, {"instance": {"create": {}}}]
    )
    def test_image_required(self, vm_conf):
        with pytest.raises(ValidationError, match="image-name"):
            validate_vm_conf(vm_conf, {}, make_config())

    def test_unknown_short_name(self):
        vm_conf = {"instance": {"create": {"image-name": "datasource://nope"}}}
        with pytest.raises(ValidationError, match="datasources"):
            validate_vm_conf(vm_conf, {}, make_config())

    def test_cloud_data_default_empty(self):
        vm_conf = {"instance": {"create": {"image-name": "https://h/i"}}}
        assert validate_vm_conf(vm_conf, {}, make_config()).cloud_data == ""


class TestValidateNodeParams:
    def _params(self, **changes):
        params = {
            "node-name": "n",
            "image-name": "i",
            "precreated_volume_names": [],
        }
        params.update(changes)
        return params

    def test_ok(self):
        validate_node_params(self._params())

    def test_volumes_required(self):
        with pytest.raises(NodeError, match="required"):
            validate_node_params(self._params(precreated_volume_names=None))

    def test_volumes_must_be_list(self):
        with pytest.raises(NodeError, match="list"):
            validate_node_params(self._params(precreated_volume_names="x"))

    @pytest.mark.parametrize("key", ["node-name", "image-name"])
    def test_required_keys(self, key):
        with pytest.raises(NodeError, match=key):
            validate_node_params(self._params(**{key: ""}))


class TestInstanceTypes:
    def test_list_sorted(self):
        api = FakeKubeApi()
        api.instancetypes = [instancetype("u1.large"), instancetype("o1.large")]
        assert list_instancetypes(api) == ["o1.large", "u1.large"]

    def test_resolve_ok(self):
        api = FakeKubeApi()
        api.instancetypes = [instancetype("o1.large")]
        assert resolve_instancetype(api, "o1.large") == "o1.large"

    def test_resolve_unknown_lists_available(self):
        api = FakeKubeApi()
        api.instancetypes = [instancetype("o1.large")]
        with pytest.raises(ValidationError, match="o1.large"):
            resolve_instancetype(api, "zz.huge")

    def test_resolve_api_failure(self):
        api = FakeKubeApi()

        def boom(*args, **kwargs):
            raise KubeApiError("x", 500)

        api.list_objects = boom
        with pytest.raises(ProviderError, match="instance types"):
            resolve_instancetype(api, "o1.large")


class TestApplyVmProfile:
    def _checker(self, api):
        return QuotaChecker(api, "test-ns", "sc")

    def test_profile_path(self):
        api = FakeKubeApi()
        api.instancetypes = [instancetype("o1.large")]
        custom = OcpVirtCustomConfig.from_mapping({})
        sizing = apply_vm_profile(custom, make_config(), api, self._checker(api))
        assert sizing.instancetype == "o1.large"
        assert sizing.cpu is None and sizing.memory is None
        assert sizing.secure_boot is True

    def test_profile_unknown(self):
        api = FakeKubeApi()
        custom = OcpVirtCustomConfig.from_mapping({"ocpvirt_profile": "nope"})
        with pytest.raises(ValidationError, match="Unknown ocpvirt_profile"):
            apply_vm_profile(custom, make_config(), api, self._checker(api))

    def test_custom_sizing_checks_limitrange(self):
        api = FakeKubeApi()
        api.limit_ranges = [limit_range(Container={"cpu": "4"})]
        custom = OcpVirtCustomConfig.from_mapping(
            {"ocpvirt_cpu": "4", "ocpvirt_memory": "8Gi"}
        )
        with pytest.raises(ValidationError, match="LimitRange"):
            apply_vm_profile(custom, make_config(), api, self._checker(api))

    def test_custom_sizing_ok_and_secure_boot(self):
        api = FakeKubeApi()
        custom = OcpVirtCustomConfig.from_mapping(
            {
                "ocpvirt_cpu": "2",
                "ocpvirt_memory": "8Gi",
                "ocpvirt_secure_boot": "false",
            }
        )
        sizing = apply_vm_profile(custom, make_config(), api, self._checker(api))
        assert (sizing.cpu, sizing.memory, sizing.instancetype) == (2, "8Gi", "")
        assert sizing.secure_boot is False
        # custom sizing never lists instance types
        assert api.count("list", "virtualmachineclusterinstancetypes") == 0


class TestNodeEntries:
    def test_consecutive_only(self):
        conf = {"nodes": {"node1": {"a": 1}, "node2": {"a": 2}, "node4": {"a": 4}}}
        assert node_entries(conf) == [{"a": 1}, {"a": 2}]

    def test_empty(self):
        assert node_entries({}) == []
