"""Tests for cephforge.providers.ibmc.provider (IbmcProvider)."""

import logging
import threading

import pytest
import yaml

from cephforge.core.exceptions import NodeError, ValidationError
from cephforge.providers.base import SSHSettings
from cephforge.providers.factory import get_provider
from cephforge.providers.ibmc import IbmcNode, IbmcProvider
from tests.unit.ibmc_fakes import (
    PLACEHOLDER_IAM,
    FakeIbmcApi,
    make_cloud_cred,
    make_cluster,
    make_platform,
    make_vm_conf,
    make_waiter,
    sdk_error,
)

RUN_ID = "RUN1"


def first(items):
    return items[0]


@pytest.fixture
def api():
    return FakeIbmcApi()


@pytest.fixture
def sleeps():
    return []


@pytest.fixture
def conf_dir(tmp_path):
    (tmp_path / "vpc-a.yaml").write_text(yaml.safe_dump(make_platform()))
    return tmp_path


def make_provider(api, sleeps, conf_dir, custom=None, cred=None, **kwargs):
    custom_config = {"ibmc_vpc": "vpc-a", "ibmc_spawn_interval": "0"}
    custom_config.update(custom or {})
    return IbmcProvider(
        cred or make_cloud_cred(),
        custom_config,
        conf_dir=conf_dir,
        api=api,
        waiter=make_waiter(),
        sleep_fn=sleeps.append,
        choice_fn=first,
        resolve_hostname=lambda _ip: None,
        **kwargs,
    )


@pytest.fixture
def provider(api, sleeps, conf_dir):
    return make_provider(api, sleeps, conf_dir)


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
        assert isinstance(get_provider("ibmc", credentials={}), IbmcProvider)

    def test_package_exports(self):
        assert IbmcProvider.name == "ibmc"
        assert IbmcNode.node_type == "ibmc"

    def test_post_create_wait_default(self):
        assert get_provider("ibmc").post_create_wait_seconds == 15


class TestValidateCredentials:
    def test_valid(self, provider):
        provider.validate_credentials()

    def test_no_api_calls(self, api, provider):
        provider.validate_credentials()
        assert api.calls == []

    def test_missing_cred_file(self, api, sleeps, conf_dir):
        provider = IbmcProvider(None, {}, conf_dir=conf_dir, api=api)
        with pytest.raises(ValidationError):
            provider.validate_credentials()

    def test_missing_key(self, api, sleeps, conf_dir):
        cred = make_cloud_cred()
        del cred["globals"]["ibm-credentials"]["dns_svc_id"]
        provider = make_provider(api, sleeps, conf_dir, cred=cred)
        with pytest.raises(ValidationError, match="dns_svc_id"):
            provider.validate_credentials()

    def test_unknown_platform(self, api, sleeps, conf_dir):
        provider = make_provider(api, sleeps, conf_dir, custom={"ibmc_vpc": "nope"})
        with pytest.raises(ValidationError):
            provider.validate_credentials()

    def test_error_does_not_show_key(self, api, sleeps, conf_dir):
        cred = make_cloud_cred(**{"service-url": "http://insecure.example.invalid"})
        provider = make_provider(api, sleeps, conf_dir, cred=cred)
        # The platform URL wins over the credentials; drop it to test the cred.
        (conf_dir / "vpc-a.yaml").write_text(
            yaml.safe_dump(make_platform(service_url=None))
        )
        with pytest.raises(ValidationError) as err:
            provider.validate_credentials()
        assert PLACEHOLDER_IAM not in str(err.value)


class TestSshSettings:
    def test_user_and_key(self, provider):
        settings = provider.ssh_settings(object())
        assert settings == SSHSettings(
            username="cephuser", private_key_path="/keys/id_test"
        )


class TestCreateNodesHappyPath:
    def test_returns_nodes_in_order(self, api, provider):
        vms = create(provider)

        assert list(vms) == ["node1", "node2", "node3"]
        assert all(isinstance(vm, IbmcNode) for vm in vms.values())
        assert vms["node1"].vmname == "ceph-inst-run1-node1-installer"
        assert vms["node2"].vmname == "ceph-inst-run1-node2"
        assert vms["node3"].vmname == "ceph-inst-run1-node3"
        assert len(api.instances) == 3

    def test_node_attributes(self, provider):
        vms = create(provider)
        assert vms["node1"].id == "node1"
        assert "installer" in vms["node1"].role
        assert vms["node2"].no_of_volumes == 2
        assert vms["node1"].no_of_volumes == 0

    def test_payloads(self, api, provider):
        create(provider)
        by_name = {p["name"]: p for p in api.prototypes}
        osd = by_name["ceph-inst-run1-node2"]
        assert [v["volume"]["capacity"] for v in osd["volume_attachments"]] == [20, 20]
        for proto in api.prototypes:
            assert proto["image"] == {"id": "img-9"}
            assert proto["zone"] == {"name": "test-1"}
            assert proto["primary_network_interface"]["subnet"] == {"id": "id-sn-1"}
            assert proto["keys"] == [{"id": "key-1"}]
            assert "FAKEKEYDATA" in proto["user_data"]

    def test_dns_records_for_every_node(self, api, provider):
        create(provider)
        assert len([r for r in api.records.values() if r["type"] == "A"]) == 3
        assert len([r for r in api.records.values() if r["type"] == "PTR"]) == 3

    def test_resources_are_resolved_once(self, api, provider):
        create(provider)
        for call in ("list_vpcs", "list_subnets", "list_images", "list_keys"):
            assert api.calls.count(call) == 1
        assert api.calls.count("list_dns_zones") == 1

    def test_custom_config_argument_overrides(self, api, sleeps, conf_dir):
        provider = IbmcProvider(
            make_cloud_cred(),
            {},
            conf_dir=conf_dir,
            api=api,
            waiter=make_waiter(),
            sleep_fn=sleeps.append,
            choice_fn=first,
            resolve_hostname=lambda _ip: None,
        )
        create(provider, custom_config={"ibmc_vpc": "vpc-a", "ibmc_profile": "cx2-2x4"})
        assert {p["profile"]["name"] for p in api.prototypes} == {"cx2-2x4"}

    def test_cluster_conf_may_be_wrapped_or_bare(self, api, provider):
        bare = make_cluster()["ceph-cluster"]
        assert len(create(provider, cluster=bare)) == 3

    def test_location_gives_datacenter_affinity(self, api, provider):
        cluster = make_cluster(
            node1={"role": ["mon"], "location": "test-2"},
            node2={"role": ["osd"]},
        )
        create(provider, cluster=cluster)
        by_name = {p["name"]: p for p in api.prototypes}
        assert by_name["ceph-inst-run1-node1"]["zone"] == {"name": "test-2"}
        assert by_name["ceph-inst-run1-node2"]["zone"] == {"name": "test-1"}

    def test_vm_conf_file_override(self, api, provider, tmp_path):
        path = tmp_path / "VM configuration.yaml"
        path.write_text(yaml.safe_dump(make_vm_conf(**{"image-name": "rhel-10"})))
        cluster = make_cluster()
        cluster["ceph-cluster"]["vm-conf"] = str(path)

        create(provider, cluster=cluster, vm_conf=make_vm_conf())

        assert {p["image"]["id"] for p in api.prototypes} == {"img-10"}


class TestBatchingAndPacing:
    def test_spawn_interval_is_applied_between_starts(self, api, sleeps, conf_dir):
        provider = make_provider(
            api,
            sleeps,
            conf_dir,
            custom={"ibmc_spawn_interval": "30"},
        )
        create(provider)
        spawn_sleeps = [s for s in sleeps if s > 1]
        # The clock does not advance (sleep is faked): starts are 30 s apart.
        assert [round(s) for s in sorted(spawn_sleeps)] == [30, 60]

    def test_no_pacing_sleep_for_zero_interval(self, api, provider, sleeps):
        create(provider)
        assert sleeps == []

    def test_max_workers_limits_concurrency(self, api, sleeps, conf_dir):
        provider = make_provider(
            api, sleeps, conf_dir, custom={"ibmc_max_workers": "1"}
        )
        active = []
        peak = []
        guard = threading.Lock()
        original = api.create_instance

        def tracked(prototype):
            with guard:
                active.append(1)
                peak.append(len(active))
            try:
                return original(prototype)
            finally:
                with guard:
                    active.pop()

        api.create_instance = tracked
        create(provider)
        assert max(peak) == 1
        assert len(api.instances) == 3


class TestFailureHandling:
    def test_soft_error_is_retried_and_cleaned_up(self, api, provider, sleeps):
        cluster = make_cluster(node1={"role": ["mon"]})
        api.dns_errors = [sdk_error(500) for _ in range(6)]

        vms = create(provider, cluster=cluster)

        assert len(vms) == 1
        assert len(api.prototypes) == 2
        # The failed first instance was removed before the retry re-used the name.
        assert len(api.instances) == 1
        assert api.deleted == ["vsi-1"]
        assert sleeps  # backoff between the attempts

    def test_error_before_instance_exists_is_retried(self, api, provider):
        cluster = make_cluster(node1={"role": ["mon"]})
        api.create_errors = [sdk_error(500)]

        vms = create(provider, cluster=cluster)

        assert len(vms) == 1
        assert len(api.instances) == 1

    def test_final_failure_leaves_nothing_of_the_failed_node(self, api, provider):
        cluster = make_cluster(
            node1={"role": ["mon"]},
            node2={"role": ["osd"]},
        )
        # Every create call of node2 fails after creating the instance (DNS failure).
        original = api.create_instance

        def create_instance(prototype):
            if prototype["name"].endswith("node2"):
                api.dns_errors.extend([sdk_error(500) for _ in range(10)])
            return original(prototype)

        api.create_instance = create_instance

        with pytest.raises(NodeError) as err:
            create(provider, cluster=cluster)

        names = [i["name"] for i in api.instances.values()]
        assert names == ["ceph-inst-run1-node1"]  # the good node stays
        assert [r["name"] for r in api.records.values() if r["type"] == "A"] == [
            "ceph-inst-run1-node1"
        ]
        assert "worker(s) failed" in str(err.value)

    def test_retries_are_bounded(self, api, provider):
        cluster = make_cluster(node1={"role": ["mon"]})
        api.create_errors = [sdk_error(500) for _ in range(20)]

        with pytest.raises(NodeError):
            create(provider, cluster=cluster)

        assert len(api.prototypes) == 3
        assert api.instances == {}

    def test_good_nodes_are_not_deleted_on_failure(self, api, provider):
        cluster = make_cluster(
            node1={"role": ["mon"]},
            node2={"role": ["osd"]},
        )
        original = api.create_instance

        def create_instance(prototype):
            if prototype["name"].endswith("node2"):
                raise sdk_error(400)
            return original(prototype)

        api.create_instance = create_instance

        with pytest.raises(NodeError):
            create(provider, cluster=cluster)

        assert [i["name"] for i in api.instances.values()] == ["ceph-inst-run1-node1"]

    def test_preexisting_instance_is_never_deleted(self, api, provider):
        api.instances["vsi-77"] = {"id": "vsi-77", "name": "ceph-inst-run1-node1"}
        cluster = make_cluster(node1={"role": ["mon"]})

        with pytest.raises(NodeError):
            create(provider, cluster=cluster)

        assert api.deleted == []
        assert "vsi-77" in api.instances
        assert api.prototypes == []

    def test_dns_failure_cleans_up_the_instance(self, api, provider):
        cluster = make_cluster(node1={"role": ["mon"]})
        api.dns_errors = [sdk_error(500) for _ in range(100)]

        with pytest.raises(NodeError):
            create(provider, cluster=cluster)

        assert api.instances == {}

    def test_node_count_mismatch(self, api, provider, monkeypatch):
        import cephforge.providers.ibmc.provider as module

        monkeypatch.setattr(module, "run_in_batches", lambda *a, **k: None)
        with pytest.raises(NodeError, match="Required number of nodes"):
            create(provider)


class TestPreflight:
    @pytest.mark.parametrize(
        "vm_conf",
        [
            make_vm_conf(**{"image-name": "nope"}),
        ],
    )
    def test_unknown_image_creates_nothing(self, api, provider, vm_conf):
        with pytest.raises(ValidationError):
            create(provider, vm_conf=vm_conf)
        assert api.prototypes == []

    def test_unknown_security_group(self, api, provider):
        api.security_groups = []
        with pytest.raises(ValidationError):
            create(provider)
        assert api.prototypes == []

    def test_unknown_key(self, api, provider):
        api.keys = []
        with pytest.raises(ValidationError):
            create(provider)
        assert api.prototypes == []

    def test_unknown_dns_zone(self, api, provider):
        api.zones = []
        with pytest.raises(ValidationError):
            create(provider)
        assert api.prototypes == []

    def test_subnet_in_wrong_zone(self, api, provider):
        api.subnets[0]["zone"] = {"name": "test-3"}
        with pytest.raises(ValidationError, match="zone"):
            create(provider)
        assert api.prototypes == []

    def test_invalid_vm_conf(self, api, provider):
        with pytest.raises(ValidationError):
            create(provider, vm_conf={"instance": {}})
        assert api.prototypes == []

    def test_no_nodes(self, api, provider):
        with pytest.raises(ValidationError):
            create(provider, cluster={"ceph-cluster": {"name": "ceph"}})
        assert api.prototypes == []


class TestNoSecretLeaks:
    def test_logs_errors_and_reprs(self, api, provider, caplog):
        caplog.set_level(logging.DEBUG)
        cluster = make_cluster(
            node1={"role": ["mon"]},
            node2={"role": ["osd"]},
        )
        api.create_errors = [sdk_error(500, f"bad {PLACEHOLDER_IAM}")]
        original = api.create_instance

        def create_instance(prototype):
            if prototype["name"].endswith("node2"):
                raise RuntimeError("boom")
            return original(prototype)

        api.create_instance = create_instance

        with pytest.raises(NodeError) as err:
            create(provider, cluster=cluster)

        text = "\n".join(
            [caplog.text, str(err.value), repr(provider.__dict__.get("_config"))]
        )
        assert "FAKEKEYDATA" not in text
        assert PLACEHOLDER_IAM not in repr(provider._config)

    def test_success_logs(self, provider, caplog):
        caplog.set_level(logging.DEBUG)
        vms = create(provider)
        text = caplog.text + "".join(repr(vm) for vm in vms.values())
        assert PLACEHOLDER_IAM not in text
        assert "FAKEKEYDATA" not in text
