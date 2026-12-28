"""Tests for cephforge.providers.ocpvirt.provider."""

import logging

import pytest
import yaml

from cephforge.core.exceptions import NodeError, ProviderError, ValidationError
from cephforge.providers import ocpvirt as ocpvirt_pkg
from cephforge.providers.base import CloudProvider, SSHSettings, to_cluster_nodes
from cephforge.providers.factory import get_provider, registered_providers
from cephforge.providers.ocpvirt import OcpVirtNode, OcpVirtProvider
from cephforge.providers.ocpvirt import provider as provider_mod
from cephforge.providers.ocpvirt.volumes import PRECREATED_LABEL
from tests.unit.ocpvirt_fakes import (
    FAKE_CLOUD_DATA,
    PLACEHOLDER_BEARER,
    FakeKubeApi,
    api_error,
    instancetype,
    make_poller,
    resource_quota,
)

NS = "test-ns"
NS_FILE = {
    "server": "https://api.example.invalid:6443",
    "namespace": NS,
    "storage_class": "test-sc",
    "network": "default",
    "datasources": {"rhel9": "datasource://os-images/rhel9"},
}
CLOUD_CRED = {
    "provider": {
        "ocpvirt": {
            "token": PLACEHOLDER_BEARER,
            "private_key_path": "/keys/id_test",
        }
    }
}
VM_CONF = {
    "instance": {
        "create": {"image-name": "datasource://rhel9"},
        "setup": FAKE_CLOUD_DATA,
    }
}
CUSTOM = {"ocpvirt_namespace": "example"}


def cluster(**extra):
    conf = {
        "name": "ceph",
        "nodes": {
            "node1": {
                "role": ["installer", "mon"],
                "no-of-volumes": 2,
                "disk-size": 20,
            },
            "node2": {"role": ["osd"], "no-of-volumes": 1, "disk-size": 20},
            "node3": {"role": ["client"]},
        },
    }
    conf.update(extra)
    return {"ceph-cluster": conf}


@pytest.fixture
def conf_dir(tmp_path):
    (tmp_path / "example.yaml").write_text(yaml.safe_dump(NS_FILE))
    return tmp_path


@pytest.fixture
def api():
    fake = FakeKubeApi()
    fake.instancetypes = [instancetype("o1.large"), instancetype("o1.small")]
    return fake


@pytest.fixture
def sleeps():
    return []


@pytest.fixture
def provider(conf_dir, api, sleeps):
    return OcpVirtProvider(
        CLOUD_CRED,
        dict(CUSTOM),
        conf_dir=conf_dir,
        api=api,
        poller=make_poller(),
        sleep_fn=sleeps.append,
    )


def run(provider, conf=None, vm_conf=VM_CONF, custom=None):
    return provider.create_nodes(conf or cluster(), vm_conf, "run1", None, custom)


class TestRegistration:
    def test_registered(self):
        assert "ocpvirt" in registered_providers()
        assert OcpVirtProvider.name == "ocpvirt"
        assert issubclass(OcpVirtProvider, CloudProvider)

    def test_package_exports(self):
        assert ocpvirt_pkg.OcpVirtProvider is OcpVirtProvider
        assert ocpvirt_pkg.OcpVirtNode is OcpVirtNode

    def test_factory_builds_provider(self, conf_dir):
        built = get_provider("ocpvirt", CLOUD_CRED, dict(CUSTOM), conf_dir=conf_dir)
        assert isinstance(built, OcpVirtProvider)
        built.validate_credentials()


class TestValidateCredentials:
    def test_ok_makes_no_api_calls(self, provider, api):
        provider.validate_credentials()
        assert api.calls == []

    def test_missing_cred_file(self, conf_dir):
        prov = OcpVirtProvider({}, dict(CUSTOM), conf_dir=conf_dir)
        with pytest.raises(ValidationError):
            prov.validate_credentials()

    def test_missing_token(self, conf_dir):
        cred = {"provider": {"ocpvirt": {"private_key_path": "/k"}}}
        prov = OcpVirtProvider(cred, dict(CUSTOM), conf_dir=conf_dir)
        with pytest.raises(ValidationError, match="token"):
            prov.validate_credentials()

    def test_missing_namespace_name(self, conf_dir):
        prov = OcpVirtProvider(CLOUD_CRED, {}, conf_dir=conf_dir)
        with pytest.raises(ValidationError, match="ocpvirt_namespace"):
            prov.validate_credentials()

    def test_missing_namespace_file(self, conf_dir):
        prov = OcpVirtProvider(
            CLOUD_CRED, {"ocpvirt_namespace": "absent"}, conf_dir=conf_dir
        )
        with pytest.raises(ValidationError, match="not found"):
            prov.validate_credentials()

    def test_invalid_custom_config(self, conf_dir):
        prov = OcpVirtProvider(
            CLOUD_CRED,
            {"ocpvirt_namespace": "example", "ocpvirt_cpu": "4"},
            conf_dir=conf_dir,
        )
        with pytest.raises(ValidationError, match="ocpvirt_memory"):
            prov.validate_credentials()

    def test_error_hides_token(self, conf_dir):
        cred = {"provider": {"ocpvirt": {"token": "bad token!"}}}
        prov = OcpVirtProvider(cred, dict(CUSTOM), conf_dir=conf_dir)
        with pytest.raises(ValidationError) as info:
            prov.validate_credentials()
        assert "bad token" not in str(info.value)


class TestSshSettings:
    def test_user_and_key(self, provider):
        settings = provider.ssh_settings(object())
        assert isinstance(settings, SSHSettings)
        assert settings.username == "cephuser"
        assert settings.private_key_path == "/keys/id_test"


class TestCreateNodes:
    def test_happy_path(self, provider, api, sleeps):
        nodes = run(provider)
        assert list(nodes) == ["node1", "node2", "node3"]
        assert all(isinstance(n, OcpVirtNode) for n in nodes.values())
        assert nodes["node1"].vmname == "ceph-run1-node1-installer"
        assert nodes["node2"].vmname == "ceph-run1-node2"
        assert nodes["node1"].volumes == [
            "ceph-run1-node1-installer-vol-0",
            "ceph-run1-node1-installer-vol-1",
        ]
        assert nodes["node2"].no_of_volumes == 1
        assert nodes["node3"].no_of_volumes == 0
        assert len(api.names("virtualmachines")) == 3
        assert len(api.names("datavolumes")) == 3
        assert len(api.secrets) == 3
        assert sleeps == []
        ips = {n.ip_address for n in nodes.values()}
        assert len(ips) == 3

    def test_instancetype_vm(self, provider, api):
        run(provider)
        vm = api.objects[("virtualmachines", NS, "ceph-run1-node3")]
        assert vm["spec"]["instancetype"]["name"] == "o1.large"

    def test_custom_config_argument_wins(self, provider, api):
        custom = {
            "ocpvirt_namespace": "example",
            "ocpvirt_cpu": "4",
            "ocpvirt_memory": "16Gi",
            "ocpvirt_secure_boot": "false",
        }
        run(provider, custom=custom)
        vm = api.objects[("virtualmachines", NS, "ceph-run1-node3")]
        domain = vm["spec"]["template"]["spec"]["domain"]
        assert "instancetype" not in vm["spec"]
        assert domain["cpu"] == {"cores": 4}
        assert domain["memory"] == {"guest": "16Gi"}
        assert domain["firmware"]["bootloader"]["efi"]["secureBoot"] is False

    def test_constructor_custom_config_is_fallback(self, conf_dir, api):
        prov = OcpVirtProvider(
            CLOUD_CRED,
            {"ocpvirt_namespace": "example", "ocpvirt_profile": "o1.small"},
            conf_dir=conf_dir,
            api=api,
            poller=make_poller(),
        )
        run(prov, custom=None)
        vm = api.objects[("virtualmachines", NS, "ceph-run1-node3")]
        assert vm["spec"]["instancetype"]["name"] == "o1.small"

    def test_unwrapped_cluster_conf(self, provider, api):
        run(provider, conf=cluster()["ceph-cluster"])
        assert len(api.names("virtualmachines")) == 3

    def test_instances_name_in_vm_name(self, provider, api):
        nodes = provider.create_nodes(cluster(), VM_CONF, "run1", "mine", None)
        assert nodes["node3"].vmname == "ceph-mine-run1-node3"

    def test_node_image_override(self, provider, api):
        conf = cluster()
        conf["ceph-cluster"]["nodes"]["node3"]["image-name"] = (
            "https://h.example/o.qcow2"
        )
        run(provider, conf=conf)
        vm = api.objects[("virtualmachines", NS, "ceph-run1-node3")]
        source = vm["spec"]["dataVolumeTemplates"][0]["spec"]["source"]
        assert source == {"http": {"url": "https://h.example/o.qcow2"}}
        vm1 = api.objects[("virtualmachines", NS, "ceph-run1-node2")]
        assert "sourceRef" in vm1["spec"]["dataVolumeTemplates"][0]["spec"]

    def test_vm_conf_file_overrides_argument(self, provider, api, tmp_path):
        inv_file = tmp_path / "inv.yaml"
        inv_file.write_text(
            yaml.safe_dump(
                {"instance": {"create": {"image-name": "https://h.example/f.qcow2"}}}
            )
        )
        run(provider, conf=cluster(**{"vm-conf": str(inv_file)}))
        vm = api.objects[("virtualmachines", NS, "ceph-run1-node3")]
        source = vm["spec"]["dataVolumeTemplates"][0]["spec"]["source"]
        assert source == {"http": {"url": "https://h.example/f.qcow2"}}

    def test_cloud_data_from_vm_conf_stored_in_secret(self, provider, api):
        run(provider)
        secret = api.secrets["ceph-run1-node3-cloudinit"]
        assert secret.string_data["userdata"] == FAKE_CLOUD_DATA

    def test_batches(self, conf_dir, api, monkeypatch):
        sizes = []
        real = provider_mod.run_in_batches

        def spy(items, size, fn):
            sizes.append((len(items), size))
            return real(items, size, fn)

        monkeypatch.setattr(provider_mod, "run_in_batches", spy)
        prov = OcpVirtProvider(
            CLOUD_CRED,
            {**CUSTOM, "pvc_batch_size": "2", "vm_batch_size": "3"},
            conf_dir=conf_dir,
            api=api,
            poller=make_poller(),
        )
        run(prov)
        assert sizes == [(3, 2), (3, 3)]

    def test_no_volume_calls_when_no_data_disks(self, provider, api):
        conf = {"ceph-cluster": {"name": "ceph", "nodes": {"node1": {"role": ["osd"]}}}}
        run(provider, conf=conf)
        assert api.count("create", "datavolumes") == 0

    def test_to_cluster_nodes_integration(self, provider):
        vms = run(provider)
        nodes = to_cluster_nodes(vms, provider.ssh_settings)
        assert nodes["node1"].username == "cephuser"
        assert nodes["node1"].private_key_path == "/keys/id_test"
        assert nodes["node1"].hostname == "ceph-run1-node1-installer"
        assert nodes["node1"].ipv4_address == vms["node1"].ip_address
        assert nodes["node1"].no_of_volumes == 2
        assert nodes["node2"].ipv4_subnet.endswith("/24")

    def test_ssh_key_override(self, provider):
        vms = run(provider)
        nodes = to_cluster_nodes(
            vms, provider.ssh_settings, ssh_private_key_override="/other/key"
        )
        assert nodes["node1"].private_key_path == "/other/key"


class TestValidationFailures:
    def test_missing_vm_conf(self, provider, api):
        with pytest.raises(ValidationError, match="VM configuration"):
            run(provider, vm_conf=None)
        assert api.names("virtualmachines") == []

    def test_no_nodes(self, provider, api):
        with pytest.raises(ValidationError, match="no nodes"):
            run(provider, conf={"ceph-cluster": {"name": "ceph"}})

    def test_unknown_profile(self, conf_dir, api):
        prov = OcpVirtProvider(
            CLOUD_CRED,
            {**CUSTOM, "ocpvirt_profile": "nope"},
            conf_dir=conf_dir,
            api=api,
        )
        with pytest.raises(ValidationError, match="Unknown ocpvirt_profile"):
            run(prov)
        assert api.names("virtualmachines") == []
        assert api.names("datavolumes") == []

    def test_cluster_section_must_be_mapping(self, provider):
        with pytest.raises(ValidationError):
            run(provider, conf={"ceph-cluster": ["x"]})

    def test_quota_failure_creates_nothing(self, provider, api):
        api.resource_quotas = [resource_quota("q", {"persistentvolumeclaims": "2"}, {})]
        with pytest.raises(ProviderError, match="Insufficient quota"):
            run(provider)
        assert api.names("virtualmachines") == []
        assert api.names("datavolumes") == []
        assert api.secrets == {}
        assert api.count("create") == 0


class TestFailureHandling:
    def test_volume_failure_cleans_up_volumes(self, provider, api):
        api.dv_create_failures["ceph-run1-node1-installer-vol-1"] = api_error(
            500, "boom"
        )
        with pytest.raises(NodeError) as info:
            run(provider)
        assert "boom" not in str(info.value)
        assert api.names("datavolumes") == []
        assert api.names("virtualmachines") == []

    def test_soft_vm_error_retries_after_cleanup(self, provider, api, sleeps):
        api.vm_create_failures["ceph-run1-node2"] = [api_error(500)]
        nodes = run(provider)
        assert nodes["node2"].vmname == "ceph-run1-node2"
        assert sleeps == [10]
        # The retry re-created the volume that the failed attempt removed.
        assert api.names("datavolumes").count("ceph-run1-node2-vol-0") == 1
        assert len(api.names("virtualmachines")) == 3
        assert len(api.secrets) == 3

    def test_retry_backoff(self, provider, api, sleeps):
        api.vm_create_failures["ceph-run1-node3"] = [api_error(500), api_error(500)]
        run(provider)
        assert sleeps == [10, 20]

    def test_soft_error_deletes_existing_vm_before_retry(self, provider, api, sleeps):
        api.vm_status["ceph-run1-node2"] = "ErrImagePull"
        real_delete = api.delete_object

        def delete_then_recover(group, version, plural, namespace, name):
            real_delete(group, version, plural, namespace, name)
            if plural == "virtualmachines":
                api.vm_status[name] = "Running"

        api.delete_object = delete_then_recover
        nodes = run(provider)
        assert nodes["node2"].ip_address
        assert sleeps == [10]
        assert api.count("delete", "virtualmachines") == 1
        assert len(api.names("virtualmachines")) == 3

    def test_persistent_failure_keeps_created_nodes_cleans_failed(
        self, provider, api, sleeps
    ):
        api.vm_create_failures["ceph-run1-node2"] = [api_error(500)] * 3
        with pytest.raises(NodeError):
            run(provider)
        assert sleeps == [10, 20]
        # node1/node3 were created and are left alone; node2's volume was removed.
        assert api.names("virtualmachines") == [
            "ceph-run1-node1-installer",
            "ceph-run1-node3",
        ]
        assert api.names("datavolumes") == [
            "ceph-run1-node1-installer-vol-0",
            "ceph-run1-node1-installer-vol-1",
        ]

    def test_foreign_resources_never_deleted(self, provider, api):
        api.objects[("datavolumes", NS, "ceph-run1-node2-vol-0")] = {
            "metadata": {"name": "ceph-run1-node2-vol-0", "labels": {}},
            "status": {"phase": "Succeeded"},
        }
        with pytest.raises(NodeError, match="not created by this tool"):
            run(provider)
        assert ("datavolumes", NS, "ceph-run1-node2-vol-0") in api.objects
        assert api.names("virtualmachines") == []

    def test_unexpected_volume_error_is_not_retried(self, provider, api, sleeps):
        api.dv_create_failures["ceph-run1-node2-vol-0"] = ValueError("bug")
        with pytest.raises(NodeError):
            run(provider)
        assert sleeps == []

    def test_node_count_mismatch(self, provider, api, monkeypatch):
        real = provider_mod.run_in_batches

        def partial(items, size, fn):
            if items and isinstance(items[0], provider_mod._NodeJob):
                items = items[:1]
            return real(items, size, fn)

        monkeypatch.setattr(provider_mod, "run_in_batches", partial)
        with pytest.raises(NodeError, match="Required number of nodes"):
            run(provider)

    def test_mismatch_cleans_volumes_of_missing_nodes_only(
        self, provider, api, monkeypatch
    ):
        real = provider_mod.run_in_batches

        def partial(items, size, fn):
            if items and isinstance(items[0], provider_mod._NodeJob):
                items = items[:1]
            return real(items, size, fn)

        monkeypatch.setattr(provider_mod, "run_in_batches", partial)
        with pytest.raises(NodeError):
            run(provider)
        # The mismatch is reported after the batches; created nodes are kept.
        assert api.names("virtualmachines") == ["ceph-run1-node1-installer"]


class TestNoLeaks:
    def test_logs_and_errors_hide_secrets(self, provider, api, caplog):
        api.vm_status["ceph-run1-node2"] = "ErrImagePull"
        api.vm_create_failures["ceph-run1-node3"] = [
            api_error(500, "server said no")
        ] * 3
        with caplog.at_level(logging.DEBUG):
            with pytest.raises(NodeError) as info:
                run(provider)
        text = caplog.text + str(info.value) + repr(provider._config)
        for secret in (PLACEHOLDER_BEARER, "FAKEKEYDATA", "ssh-ed25519", "BEGIN CERT"):
            assert secret not in text

    def test_dv_labels_marker(self, provider, api):
        run(provider)
        for (plural, _ns, _name), body in api.objects.items():
            if plural == "datavolumes":
                assert body["metadata"]["labels"][PRECREATED_LABEL] == "true"
