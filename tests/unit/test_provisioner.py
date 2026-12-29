"""Tests for cephforge.providers.provisioner (fake provider and SSH, no network)."""

import stat

import pytest
import yaml

from cephforge.core import logger as log
from cephforge.core.config import PreparedRun, RunInputs
from cephforge.core.exceptions import ProviderError, ValidationError
from cephforge.providers import factory
from cephforge.providers import provisioner as prov
from cephforge.providers.base import SSHSettings
from tests.unit.provision_fakes import KEY_PATH, FakeProvider, FakeSSH, reset_provider

SECRET = "s3cr3t-pass-phrase"

LAYOUT = {
    "ceph": [
        {"node_id": "node1", "ip_address": "10.1.0.1", "roles": ["mon", "mgr"]},
        {
            "node_id": "node2",
            "ip_address": "10.1.0.2",
            "roles": ["osd"],
            "volumes": 2,
        },
    ]
}


@pytest.fixture(autouse=True)
def _provider(monkeypatch):
    reset_provider(layout=LAYOUT)
    monkeypatch.setitem(factory._REGISTRY, "ibmc", FakeProvider)
    monkeypatch.setitem(factory._REGISTRY, "ocpvirt", FakeProvider)
    yield
    log.close_handlers()
    reset_provider()


@pytest.fixture(autouse=True)
def fake_ssh(monkeypatch):
    ssh = FakeSSH().install(monkeypatch)
    ssh.disks = {"node2": ["/dev/vdb", "/dev/vdc"]}
    return ssh


@pytest.fixture
def sleeps():
    return []


def make_inputs(tmp_path, **kw):
    for name in ("conf.yaml", "os-conf.yaml", "cred.yaml"):
        (tmp_path / name).write_text("{}")
    values = dict(
        provider="ocpvirt",
        topology=tmp_path / "conf.yaml",
        os_conf=tmp_path / "os-conf.yaml",
        output_cluster_conf=tmp_path / "out" / "cluster.yaml",
        env="my-vms",
        credentials=tmp_path / "cred.yaml",
    )
    values.update(kw)
    return RunInputs(**values)


def make_conf(*names):
    return {
        "apiVersion": "cephforge.io/v1alpha1",
        "kind": "Topology",
        "metadata": {"name": "test"},
        "spec": {
            "ceph-cluster": [
                {"name": n, "nodes": {"node1": {"role": ["mon"]}}} for n in names
            ]
        },
    }


def make_provisioner(tmp_path, conf=None, sleeps=None, **kw):
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    logger = log.setup_logger(run_dir, "debug", disable_console_log=True)
    inputs = make_inputs(tmp_path, **kw)
    prepared = PreparedRun(
        conf or make_conf("ceph"), {"instance": {}}, {"token": SECRET}, None
    )
    return prov.Provisioner(
        inputs,
        prepared,
        run_dir,
        logger,
        run_id="RUN123",
        sleep_fn=(sleeps if sleeps is not None else []).append,
    )


def log_text(tmp_path):
    return (tmp_path / "run" / log.LOG_FILE_NAME).read_text()


class TestHappyPath:
    def test_creates_the_systems_and_prints_a_summary(self, tmp_path, capsys):
        p = make_provisioner(tmp_path)
        assert p.run() == 0
        out = capsys.readouterr().out
        assert "Cluster: ceph" in out
        assert str(p.inputs.output_cluster_conf) in out
        assert "node1" in out and "10.1.0.1" in out and "mon,mgr" in out
        assert "node2" in out and "10.1.0.2" in out and "osd" in out
        assert str(tmp_path / "run") in out

    def test_provider_receives_cred_custom_config_and_args(self, tmp_path):
        p = make_provisioner(tmp_path, custom_config={"a": "b"})
        assert p.run() == 0
        provider = FakeProvider.instances[0]
        assert provider.cloud_cred == {"token": SECRET}
        assert provider.custom_config == {"a": "b"}
        call = provider.calls[0]
        assert call["run_id"] == "RUN123"
        assert call["instances_name"] == "my-vms"
        assert call["custom_config"] == {"a": "b"}
        assert call["cluster_conf"]["name"] == "ceph"
        assert call["vm_conf"] == {"instance": {}}

    def test_cluster_vm_conf_override_is_passed_through_unchanged(self, tmp_path):
        conf = make_conf("ceph")
        conf["spec"]["ceph-cluster"][0]["vm-conf"] = str(tmp_path / "other")
        assert make_provisioner(tmp_path, conf=conf).run() == 0
        call = FakeProvider.instances[0].calls[0]
        assert call["cluster_conf"]["vm-conf"] == str(tmp_path / "other")

    def test_writes_the_cluster_conf(self, tmp_path):
        p = make_provisioner(tmp_path)
        assert p.run() == 0
        store = p.inputs.output_cluster_conf
        conf = yaml.safe_load(store.read_text())
        cluster = conf["spec"]["ceph-cluster"][0]
        assert cluster["name"] == "ceph"
        assert cluster["networks"] == {"public": ["10.1.0.0/24"]}
        nodes = cluster["nodes"]
        assert nodes["node1"]["role"] == ["mon", "mgr"]
        assert nodes["node1"]["root-private-key"] == KEY_PATH
        assert "volumes" not in nodes["node1"]
        assert nodes["node2"]["volumes"] == ["/dev/vdb", "/dev/vdc"]
        # the hostname reported by the node wins over the provider's
        assert nodes["node1"]["hostname"] == "node1.example.com"

    def test_output_cluster_conf_is_private_and_header_present(self, tmp_path):
        p = make_provisioner(tmp_path)
        assert p.run() == 0
        store = p.inputs.output_cluster_conf
        assert stat.S_IMODE(store.stat().st_mode) == 0o600
        assert store.read_text().startswith("# Generated by cephforge")
        assert "run id RUN123" in store.read_text()

    def test_output_dir_is_created(self, tmp_path):
        store = tmp_path / "x" / "y" / "cluster.yaml"
        assert make_provisioner(tmp_path, output_cluster_conf=store).run() == 0
        assert store.is_file()

    def test_ssh_override_and_host_key_flags(self, tmp_path):
        p = make_provisioner(
            tmp_path,
            ssh_private_key=tmp_path / "mykey",
            strict_host_key_checking=True,
        )
        assert p.run() == 0
        node = p.clusters[0].nodes[0]
        assert node.private_key_path == str(tmp_path / "mykey")
        assert node.strict_host_key_checking is True
        conf = yaml.safe_load(p.inputs.output_cluster_conf.read_text())
        key = conf["spec"]["ceph-cluster"][0]["nodes"]["node1"]["root-private-key"]
        assert key == str(tmp_path / "mykey")

    def test_use_ipv6_reaches_the_nodes(self, tmp_path):
        p = make_provisioner(tmp_path, use_ipv6=True)
        assert p.run() == 0
        assert p.clusters[0].use_ipv6 is True
        assert all(node.use_ipv6 for node in p.clusters[0].nodes)

    def test_run_id_is_generated_when_omitted(self, tmp_path):
        p = make_provisioner(tmp_path)
        other = prov.Provisioner(p.inputs, p.prepared, p.run_dir, p.logger)
        assert len(other.run_id) == 6

    def test_credentials_are_validated_before_creation(self, tmp_path):
        calls = []
        original = FakeProvider.validate_credentials

        def validate(self):
            calls.append(("validate", len(self.calls)))
            original(self)

        FakeProvider.validate_credentials = validate
        try:
            assert make_provisioner(tmp_path).run() == 0
        finally:
            FakeProvider.validate_credentials = original
        assert calls == [("validate", 0)]


class TestSsh:
    def test_connects_to_every_node_and_closes(self, tmp_path, fake_ssh):
        assert make_provisioner(tmp_path).run() == 0
        assert sorted(fake_ssh.connected) == ["node1", "node2"]
        assert sorted(fake_ssh.closed) == ["node1", "node2"]

    def test_hostname_reported_by_the_node_is_adopted(self, tmp_path, fake_ssh, capsys):
        fake_ssh.hostnames["node1"] = "real-node1.example.com"
        assert make_provisioner(tmp_path).run() == 0
        assert "real-node1.example.com" in capsys.readouterr().out

    def test_unusable_reported_hostname_is_ignored(self, tmp_path, fake_ssh, capsys):
        fake_ssh.hostnames["node1"] = "bad host; rm -rf /"
        assert make_provisioner(tmp_path).run() == 0
        out = capsys.readouterr().out
        assert "node1-vm" in out and "rm -rf" not in out

    def test_ssh_settings_of_the_provider_are_used(self, tmp_path, monkeypatch):
        nodes = []
        monkeypatch.setattr(
            prov.Provisioner, "_connect_node", lambda self, node: nodes.append(node)
        )
        assert make_provisioner(tmp_path).run() == 0
        assert {n.username for n in nodes} == {"cephuser"}
        assert {n.private_key_path for n in nodes} == {KEY_PATH}
        assert not any(n.strict_host_key_checking for n in nodes)

    def test_key_override_and_strict_host_keys(self, tmp_path, monkeypatch):
        nodes = []
        monkeypatch.setattr(
            prov.Provisioner, "_connect_node", lambda self, node: nodes.append(node)
        )
        p = make_provisioner(
            tmp_path,
            ssh_private_key=tmp_path / "mykey",
            strict_host_key_checking=True,
        )
        assert p.run() == 0
        assert {n.private_key_path for n in nodes} == {str(tmp_path / "mykey")}
        assert all(n.strict_host_key_checking for n in nodes)

    def test_connect_failures_are_aggregated_and_connections_closed(
        self, tmp_path, fake_ssh, capsys
    ):
        fake_ssh.connect_fail = {"node1": "refused", "node2": "timeout"}
        assert make_provisioner(tmp_path).run() == 1
        err = capsys.readouterr().err
        assert "SSH connect failed on 2 of 2 nodes" in err
        assert "NOT deleted" in err and "10.1.0.1" in err
        assert sorted(fake_ssh.closed) == ["node1", "node2"]


class TestOneCloudBootstrap:
    def test_bootstrap_runs_for_nodes_with_bootstrap_key(self, tmp_path, monkeypatch):
        reset_provider(
            layout=LAYOUT,
            post_create_wait_seconds=75,
            ssh=SSHSettings(
                username="onecloud-user",
                root_username="onecloud-user",
                private_key_path=KEY_PATH,
                bootstrap_key_path="/keys/bootstrap",
                bootstrap_key_password=SECRET,
            ),
        )
        calls = []
        monkeypatch.setattr(
            prov, "bootstrap_node", lambda node, run_dir: calls.append(node.id)
        )
        assert make_provisioner(tmp_path).run() == 0
        assert sorted(calls) == ["node1", "node2"]
        assert SECRET not in log_text(tmp_path)

    def test_no_bootstrap_without_bootstrap_key(self, tmp_path, monkeypatch):
        calls = []
        monkeypatch.setattr(prov, "bootstrap_node", lambda *a, **k: calls.append(a))
        make_provisioner(tmp_path).run()
        assert calls == []


class TestWait:
    def test_default_wait_is_15(self, tmp_path, sleeps):
        assert make_provisioner(tmp_path, sleeps=sleeps).run() == 0
        assert sleeps == [15]

    def test_provider_wait_is_used(self, tmp_path, sleeps):
        reset_provider(layout=LAYOUT, post_create_wait_seconds=75)
        assert make_provisioner(tmp_path, sleeps=sleeps).run() == 0
        assert sleeps == [75]

    def test_zero_wait_does_not_sleep(self, tmp_path, sleeps):
        reset_provider(layout=LAYOUT, post_create_wait_seconds=0)
        assert make_provisioner(tmp_path, sleeps=sleeps).run() == 0
        assert sleeps == []

    def test_wait_happens_before_connect(self, tmp_path, fake_ssh):
        order = []
        p = make_provisioner(tmp_path)
        p._sleep = lambda s: order.append(("sleep", len(fake_ssh.connected)))
        assert p.run() == 0
        assert order == [("sleep", 0)]


class TestMultiCluster:
    def test_two_clusters(self, tmp_path, fake_ssh, capsys):
        layout = {
            "a": [{"node_id": "node1", "ip_address": "10.1.0.1", "roles": ["mon"]}],
            "b": [{"node_id": "node1", "ip_address": "10.2.0.1", "roles": ["mon"]}],
        }
        reset_provider(layout=layout)
        p = make_provisioner(tmp_path, conf=make_conf("a", "b"))
        assert p.run() == 0
        assert [c["cluster"] for c in FakeProvider.instances[0].calls] == ["a", "b"]
        assert sorted(fake_ssh.connected) == ["node1", "node1"]
        out = capsys.readouterr().out
        assert "Cluster: a" in out and "Cluster: b" in out

    def test_duplicate_cluster_names_fail_before_creation(self, tmp_path, capsys):
        p = make_provisioner(tmp_path, conf=make_conf("a", "a"))
        assert p.run() == 1
        assert "used twice" in capsys.readouterr().err
        assert FakeProvider.instances == []

    def test_default_cluster_name(self, tmp_path):
        conf = {
            "apiVersion": "cephforge.io/v1alpha1",
            "kind": "Topology",
            "metadata": {"name": "default"},
            "spec": {"ceph-cluster": [{"nodes": {"node1": {"role": ["mon"]}}}]},
        }
        reset_provider(layout={"ceph": LAYOUT["ceph"]})
        assert make_provisioner(tmp_path, conf=conf).run() == 0
        assert FakeProvider.instances[0].calls[0]["cluster"] == "ceph"


class TestFailures:
    def test_credential_error_creates_nothing(self, tmp_path, capsys):
        reset_provider(
            layout=LAYOUT, validate_error=ValidationError("Bad credentials.")
        )
        assert make_provisioner(tmp_path).run() == 1
        assert FakeProvider.instances[0].calls == []
        err = capsys.readouterr().err
        assert "Bad credentials." in err and "No systems were created" in err

    def test_unsupported_cloud(self, tmp_path, capsys, monkeypatch):
        monkeypatch.delitem(factory._REGISTRY, "ocpvirt")
        assert make_provisioner(tmp_path).run() == 1
        assert "not a registered provider" in capsys.readouterr().err

    def test_provider_failure_keeps_nodes_and_lists_them(self, tmp_path, capsys):
        layout = {
            "a": [{"node_id": "node1", "ip_address": "10.1.0.1", "roles": ["mon"]}],
            "b": [{"node_id": "node1", "ip_address": "10.2.0.1", "roles": ["mon"]}],
        }
        reset_provider(layout=layout, fail_on_cluster="b")
        assert make_provisioner(tmp_path, conf=make_conf("a", "b")).run() == 1

        err = capsys.readouterr().err
        assert "Provisioning failed: Required number of nodes not created" in err
        assert "NOT deleted" in err
        assert "RUN123" in err and "my-vms" in err
        assert "a: node1 node1-vm 10.1.0.1" in err
        assert "cephforge.log" in err
        provider = FakeProvider.instances[0]
        assert provider.vms and not any(vm.deleted for vm in provider.vms)

    def test_provider_failure_without_created_nodes(self, tmp_path, capsys):
        reset_provider(layout=LAYOUT, fail_on_cluster="ceph")
        assert make_provisioner(tmp_path).run() == 1
        err = capsys.readouterr().err
        assert "No systems were reported by the provider" in err
        assert "nothing is deleted" in err

    def test_unexpected_provider_error_is_generic(self, tmp_path, capsys, monkeypatch):
        def boom(self, *args):
            raise RuntimeError(f"token={SECRET} leaked")

        monkeypatch.setattr(FakeProvider, "create_nodes", boom)
        assert make_provisioner(tmp_path).run() == 1
        err = capsys.readouterr().err
        assert "unexpected error (RuntimeError)" in err
        assert SECRET not in err and SECRET not in log_text(tmp_path)

    def test_provider_error_message_is_redacted(self, tmp_path, capsys, monkeypatch):
        def boom(self, *args):
            raise ProviderError(f"request failed, password={SECRET}")

        monkeypatch.setattr(FakeProvider, "create_nodes", boom)
        assert make_provisioner(tmp_path).run() == 1
        assert SECRET not in capsys.readouterr().err
        assert SECRET not in log_text(tmp_path)

    def test_volume_capture_failure(self, tmp_path, fake_ssh, capsys):
        fake_ssh.disks = {"node2": []}
        p = make_provisioner(tmp_path)
        assert p.run() == 1
        err = capsys.readouterr().err
        assert "Volume capture failed on 1 of 1 nodes" in err
        assert "node2" in err and "NOT deleted" in err
        assert not p.inputs.output_cluster_conf.exists()
        assert sorted(fake_ssh.closed) == ["node1", "node2"]

    def test_volume_read_error_is_reported(self, tmp_path, fake_ssh, capsys):
        fake_ssh.disk_fail = {"node2": "lsblk failed"}
        assert make_provisioner(tmp_path).run() == 1
        assert "lsblk failed" in capsys.readouterr().err

    def test_missing_key_path_fails_after_connect_and_keeps_systems(
        self, tmp_path, capsys
    ):
        reset_provider(layout=LAYOUT, ssh=SSHSettings(username="cephuser"))
        assert make_provisioner(tmp_path).run() == 1
        err = capsys.readouterr().err
        assert "root-private-key" in err and "--ssh-private-key" in err
        assert "Created systems:" in err

    def test_existing_output_cluster_conf_survives_failure(self, tmp_path, fake_ssh):
        store = tmp_path / "out" / "cluster.yaml"
        store.parent.mkdir()
        store.write_text("previous")
        fake_ssh.connect_fail = {"node1": "refused"}
        make_provisioner(tmp_path).run()
        assert store.read_text() == "previous"

    def test_output_cluster_conf_equal_to_input_is_refused(self, tmp_path):
        p = make_provisioner(tmp_path, output_cluster_conf=tmp_path / "os-conf.yaml")
        assert p.run() == 1
        assert (tmp_path / "os-conf.yaml").read_text() == "{}"

    def test_output_dir_cannot_be_created(self, tmp_path, capsys):
        blocker = tmp_path / "blocker"
        blocker.write_text("x")
        p = make_provisioner(tmp_path, output_cluster_conf=blocker / "sub" / "c.yaml")
        assert p.run() == 1
        assert "cannot be created" in capsys.readouterr().err
        assert FakeProvider.instances == []

    def test_keyboard_interrupt_reports_kept_systems_and_reraises(
        self, tmp_path, capsys, monkeypatch
    ):
        original = FakeProvider.create_nodes

        def create(self, cluster_conf, *args):
            if cluster_conf["name"] == "b":
                raise KeyboardInterrupt
            return original(self, cluster_conf, *args)

        layout = {
            "a": [{"node_id": "node1", "ip_address": "10.1.0.1", "roles": ["mon"]}]
        }
        reset_provider(layout=layout)
        monkeypatch.setattr(FakeProvider, "create_nodes", create)
        p = make_provisioner(tmp_path, conf=make_conf("a", "b"))
        with pytest.raises(KeyboardInterrupt):
            p.run()
        err = capsys.readouterr().err
        assert "interrupted" in err and "NOT deleted" in err
        assert "10.1.0.1" in err


class TestNoSecrets:
    def test_summary_and_logs_hold_no_secrets(self, tmp_path, capsys):
        assert make_provisioner(tmp_path).run() == 0
        captured = capsys.readouterr()
        assert SECRET not in captured.out + captured.err
        assert SECRET not in log_text(tmp_path)

    def test_failure_output_holds_no_secrets(self, tmp_path, capsys):
        reset_provider(layout=LAYOUT, fail_on_cluster="ceph")
        make_provisioner(tmp_path).run()
        captured = capsys.readouterr()
        assert SECRET not in captured.out + captured.err
        assert SECRET not in log_text(tmp_path)


class TestKeepOpen:
    def test_connections_are_closed_by_default(self, tmp_path, fake_ssh):
        assert make_provisioner(tmp_path).run() == 0
        assert sorted(fake_ssh.closed) == ["node1", "node2"]

    def test_connections_stay_open_on_success(self, tmp_path, fake_ssh):
        p = make_provisioner(tmp_path)
        p.keep_open = True
        assert p.run() == 0
        assert fake_ssh.closed == []
        assert [node.id for cluster in p.clusters for node in cluster] == [
            "node1",
            "node2",
        ]

    def test_connections_stay_open_on_failure(self, tmp_path, fake_ssh):
        fake_ssh.disk_fail = {"node2": "disk error"}
        p = make_provisioner(tmp_path)
        p.keep_open = True
        assert p.run() == 1
        assert fake_ssh.closed == []
