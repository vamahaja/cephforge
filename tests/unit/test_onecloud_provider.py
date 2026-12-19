"""Tests for cephforge.providers.onecloud.provider (OnecloudProvider)."""

import logging

import pytest
import yaml

from cephforge.core.exceptions import NodeError, ValidationError
from cephforge.providers.base import SSHSettings
from cephforge.providers.factory import get_provider
from cephforge.providers.onecloud import OnecloudNode, OnecloudProvider
from cephforge.providers.onecloud import provider as provider_mod
from cephforge.providers.onecloud.api import OnecloudApiError
from tests.unit.onecloud_fakes import (
    PLACEHOLDER_TOKEN,
    FakeOnecloudApi,
    image,
    make_cloud_cred,
    make_cluster,
    make_vm_conf,
    make_waiter,
)

RUN_ID = "RUN1"


@pytest.fixture
def api():
    return FakeOnecloudApi()


def make_provider(api, custom=None, cred=None, **kwargs):
    return OnecloudProvider(
        cred or make_cloud_cred(),
        custom or {},
        api=api,
        waiter=make_waiter(),
        **kwargs,
    )


@pytest.fixture
def provider(api):
    return make_provider(api)


def create(provider, cluster=None, vm_conf=None, custom_config=None, name="inst"):
    return provider.create_nodes(
        cluster or make_cluster(),
        vm_conf or make_vm_conf(),
        RUN_ID,
        name,
        custom_config,
    )


class TestRegistration:
    def test_registered(self):
        assert isinstance(get_provider("onecloud", credentials={}), OnecloudProvider)

    def test_package_exports(self):
        assert OnecloudProvider.name == "onecloud"
        assert OnecloudNode.node_type == "onecloud"

    def test_post_create_wait_is_75_seconds(self):
        assert get_provider("onecloud").post_create_wait_seconds == 75


class TestValidateCredentials:
    def test_valid(self, provider):
        provider.validate_credentials()

    def test_no_api_calls(self, api, provider):
        provider.validate_credentials()
        assert api.calls == []

    def test_missing_cred_file(self, api):
        with pytest.raises(ValidationError):
            OnecloudProvider(None, {}, api=api).validate_credentials()

    def test_missing_key(self, api):
        cred = make_cloud_cred()
        del cred["globals"]["onecloud-credentials"]["base_url"]
        with pytest.raises(ValidationError, match="base_url"):
            make_provider(api, cred=cred).validate_credentials()

    def test_invalid_custom_config(self, api):
        provider = make_provider(api, custom={"onecloud_vlan": "x"})
        with pytest.raises(ValidationError, match="onecloud_vlan"):
            provider.validate_credentials()

    def test_error_does_not_show_the_token(self, api):
        cred = make_cloud_cred(base_url="http://insecure.example.invalid")
        with pytest.raises(ValidationError) as err:
            make_provider(api, cred=cred).validate_credentials()
        assert PLACEHOLDER_TOKEN not in str(err.value)


class TestSshSettings:
    def test_user_and_keys(self, provider):
        assert provider.ssh_settings(object()) == SSHSettings(
            username="onecloud-user",
            root_username="onecloud-user",
            private_key_path="/keys/id_test",
            bootstrap_key_path="/keys/id_boot",
            bootstrap_key_password="boot-pass-0000",
        )

    def test_passwords_not_in_repr(self, provider):
        assert "boot-pass-0000" not in repr(provider.ssh_settings(object()))


class TestCreateNodes:
    def test_returns_nodes_in_order(self, provider):
        vms = create(provider)
        assert list(vms) == ["node1", "node2", "node3"]
        assert all(isinstance(vm, OnecloudNode) for vm in vms.values())
        assert [vm.id for vm in vms.values()] == ["node1", "node2", "node3"]
        assert vms["node1"].role == ["installer", "mon"]

    def test_node_contract(self, provider):
        vm = create(provider)["node2"]
        assert vm.vmname == "ci-inst-RUN1-node2"
        assert vm.ip_address.startswith("10.0.0.")
        assert vm.subnet.endswith("/24")
        assert vm.no_of_volumes == 2

    def test_cluster_body(self, api, provider):
        create(provider)
        (body,) = api.bodies
        assert body["name"] == "ceph-inst-RUN1"
        assert body["imageID"] == 537
        assert body["projectID"] == 808
        assert body["site"] == "POK"  # credentials win over the VM configuration
        assert body["groupID"] == 1
        assert body["resources"] == "medium"
        assert body["VLAN"] == 2231
        assert "arch" not in body
        assert [v["vmname"] for v in body["virtualMachines"]] == [
            "ci-inst-RUN1-node1",
            "ci-inst-RUN1-node2",
            "ci-inst-RUN1-node3",
        ]
        assert "disks" not in body["virtualMachines"][0]
        assert body["virtualMachines"][1]["disks"] == [
            {"size_gb": 20},
            {"size_gb": 20},
        ]

    def test_arch_is_sent_only_when_explicit(self, api, provider):
        create(provider, vm_conf=make_vm_conf(arch="s390x"))
        assert api.bodies[0]["arch"] == "s390x"

    def test_vlan_omitted_when_the_site_has_none(self, api, provider):
        api.networks = {"data": []}
        create(provider)
        assert "VLAN" not in api.bodies[0]

    def test_cluster_conf_wrapper_is_accepted(self, provider):
        vms = create(provider, cluster={"ceph-cluster": make_cluster()})
        assert len(vms) == 3

    def test_custom_config_argument_overrides(self, api, provider):
        create(provider, custom_config={"onecloud_site": "AUS"})
        assert api.bodies[0]["site"] == "AUS"

    def test_vm_conf_file_of_the_cluster(self, api, provider, tmp_path):
        path = tmp_path / "vm.yaml"
        path.write_text(yaml.safe_dump(make_vm_conf(resources="large")))
        cluster = make_cluster()
        cluster["vm-conf"] = str(path)
        create(provider, cluster=cluster)
        assert api.bodies[0]["resources"] == "large"

    def test_waits_until_the_vms_run(self, api, provider):
        api.states = ["provisioning", "provisioning"]
        create(provider)
        polls = [c for c in api.calls if c[0] == "list_cluster_vms"]
        assert len(polls) == 3

    def test_list_errors_are_tolerated_until_the_timeout(self, api):
        api.list_error = OnecloudApiError("down")
        with pytest.raises(NodeError, match="not ready"):
            create(make_provider(api))

    def test_timeout_message_names_the_leftover(self, api):
        api.states = ["provisioning"] * 1000
        with pytest.raises(NodeError, match="not deleted"):
            create(make_provider(api))
        assert api.deleted == []

    def test_missing_vm(self, api):
        api.skip_vms = ["ci-inst-RUN1-node3"]
        with pytest.raises(NodeError):
            create(make_provider(api))

    def test_disk_mismatch(self, api):
        api.disk_override = {"ci-inst-RUN1-node2": [20]}
        with pytest.raises(NodeError, match="extra disks mismatch"):
            create(make_provider(api))

    def test_nothing_is_deleted_on_failure(self, api):
        api.disk_override = {"ci-inst-RUN1-node2": [20]}
        with pytest.raises(NodeError):
            create(make_provider(api))
        assert api.deleted == []

    def test_validation_error_before_any_api_call(self, api, provider):
        with pytest.raises(ValidationError):
            create(provider, vm_conf={"instance": {}})
        assert api.calls == []

    def test_no_nodes(self, api, provider):
        with pytest.raises(ValidationError, match="no nodes"):
            create(provider, cluster={"name": "x"})
        assert api.calls == []

    def test_api_error_is_not_retried(self, api, provider):
        api.create_error = OnecloudApiError("POST /clusters failed", status=500)
        with pytest.raises(OnecloudApiError):
            create(provider)
        assert len(api.bodies) == 1

    def test_logs_do_not_contain_secrets(self, provider, caplog):
        caplog.set_level(logging.DEBUG)
        create(provider)
        assert PLACEHOLDER_TOKEN not in caplog.text
        assert "boot-pass-0000" not in caplog.text


class TestImageRetry:
    def test_another_image_is_tried_when_rejected(self, api, provider):
        api.images = [image(537), image(538)]
        api.reject_images = [537]
        create(provider)
        assert [b["imageID"] for b in api.bodies] == [537, 538]

    def test_gives_up_when_every_image_is_rejected(self, api, provider):
        api.images = [image(1), image(2)]
        api.reject_images = [1, 2]
        with pytest.raises(ValidationError, match="No usable"):
            create(provider, vm_conf=make_vm_conf(image_id=1))
        assert len(api.bodies) == 2

    def test_attempts_are_bounded(self, api, provider, monkeypatch):
        monkeypatch.setattr(provider_mod, "MAX_IMAGE_ATTEMPTS", 2)
        api.images = [image(n) for n in range(1, 10)]
        api.reject_images = list(range(1, 10))
        with pytest.raises(NodeError, match="No image was accepted"):
            create(provider, vm_conf=make_vm_conf(image_id=1))
        assert len(api.bodies) == 2
