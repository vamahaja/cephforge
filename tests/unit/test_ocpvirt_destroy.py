"""Tests for OcpVirtProvider.destroy_nodes."""

import pytest

from cephforge.providers.ocpvirt.node import VM_PLURAL
from cephforge.providers.ocpvirt.provider import OcpVirtProvider
from cephforge.providers.ocpvirt.resources import (
    cloudinit_secret_name,
)
from cephforge.providers.ocpvirt.volumes import DATAVOLUME_PLURAL
from tests.unit.ocpvirt_fakes import FakeKubeApi, make_config, make_poller


@pytest.fixture
def api():
    return FakeKubeApi()


@pytest.fixture
def poller():
    return make_poller()


@pytest.fixture
def provider(api, poller, tmp_path):
    ns_dir = tmp_path / "ocpvirt"
    ns_dir.mkdir()
    (ns_dir / "rdu3.yaml").write_text("{}")
    p = OcpVirtProvider(
        {"provider": {"ocpvirt": {"server": "https://api", "token": "tok"}}},
        {"ocpvirt_namespace": "rdu3"},
        conf_dir=ns_dir,
        api=api,
        poller=poller,
    )
    p._config = make_config(namespace="test-ns")
    return p


class TestOcpVirtDestroy:
    def test_dry_run_discovers_without_deleting(self, provider, api):
        vm_name = "ceph-myenv-run1-node1"
        secret_name = cloudinit_secret_name(vm_name)
        dv_name = f"{vm_name}-vol-0"

        api.objects[(VM_PLURAL, "test-ns", vm_name)] = {
            "metadata": {"name": vm_name},
            "spec": {
                "template": {
                    "spec": {
                        "volumes": [
                            {"dataVolume": {"name": dv_name}},
                            {"cloudInitNoCloud": {"secretRef": {"name": secret_name}}},
                        ]
                    }
                }
            },
        }
        api.objects[(DATAVOLUME_PLURAL, "test-ns", dv_name)] = {
            "metadata": {"name": dv_name}
        }
        api.secrets[secret_name] = {"metadata": {"name": secret_name}}

        cluster_conf = {"ceph-cluster": {"name": "ceph"}}
        result = provider.destroy_nodes(
            cluster_conf,
            instances_name="myenv",
            custom_config={"ocpvirt_namespace": "rdu3"},
            dry_run=True,
        )

        assert result.vms == [vm_name]
        assert dv_name in result.volumes
        assert secret_name in result.secrets
        # Ensure objects were NOT deleted
        assert (VM_PLURAL, "test-ns", vm_name) in api.objects
        assert api.count("delete", VM_PLURAL) == 0

    def test_destroy_deletes_vms_volumes_and_secrets(self, provider, api):
        vm_name = "ceph-myenv-run1-node1"
        secret_name = cloudinit_secret_name(vm_name)
        dv_name = f"{vm_name}-vol-0"

        api.objects[(VM_PLURAL, "test-ns", vm_name)] = {
            "metadata": {"name": vm_name},
            "spec": {
                "template": {
                    "spec": {
                        "volumes": [
                            {"dataVolume": {"name": dv_name}},
                            {"cloudInitNoCloud": {"secretRef": {"name": secret_name}}},
                        ]
                    }
                }
            },
        }
        api.objects[(DATAVOLUME_PLURAL, "test-ns", dv_name)] = {
            "metadata": {"name": dv_name}
        }
        api.secrets[secret_name] = {"metadata": {"name": secret_name}}

        cluster_conf = {"ceph-cluster": {"name": "ceph"}}
        result = provider.destroy_nodes(
            cluster_conf,
            instances_name="myenv",
            custom_config={"ocpvirt_namespace": "rdu3"},
            dry_run=False,
        )

        assert result.vms == [vm_name]
        assert dv_name in result.volumes
        assert secret_name in result.secrets
        # Ensure objects were deleted
        assert (VM_PLURAL, "test-ns", vm_name) not in api.objects
        assert (DATAVOLUME_PLURAL, "test-ns", dv_name) not in api.objects

    def test_destroy_when_nothing_matches(self, provider, api):
        cluster_conf = {"ceph-cluster": {"name": "ceph"}}
        result = provider.destroy_nodes(
            cluster_conf,
            instances_name="nonexistent",
            custom_config={"ocpvirt_namespace": "rdu3"},
            dry_run=False,
        )
        assert result.vms == []
        assert result.volumes == []
        assert result.secrets == []
