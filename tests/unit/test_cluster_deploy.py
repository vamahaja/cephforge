"""Tests for cephforge.cluster.deploy (fake provider and SSH, steps patched)."""

import pytest

from cephforge.cluster import deploy as d
from cephforge.cluster.build import ResolvedBuild
from cephforge.cluster.options import CustomOptions
from cephforge.core import logger as log
from cephforge.core.config import PreparedRun, RunInputs
from cephforge.core.exceptions import NodeError
from cephforge.providers import factory
from tests.unit.provision_fakes import FakeProvider, FakeSSH, reset_provider

SECRET = "s3cr3t-pass-phrase"
BUILD = ResolvedBuild(
    flavor="redhat",
    release="9.1",
    ceph_repo_url="https://repo.invalid/ceph",
    ceph_base_image="registry.invalid/ceph/ceph:1",
)
LAYOUT = {
    "one": [
        {"node_id": "node1", "ip_address": "10.1.0.1", "roles": ["mon", "mgr"]},
        {"node_id": "node2", "ip_address": "10.1.0.2", "roles": ["osd"]},
    ],
    "two": [{"node_id": "node1", "ip_address": "10.2.0.1", "roles": ["mon"]}],
}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    reset_provider(layout=LAYOUT)
    monkeypatch.setitem(factory._REGISTRY, "ocpvirt", FakeProvider)
    yield
    log.close_handlers()
    reset_provider()


@pytest.fixture
def ssh(monkeypatch):
    return FakeSSH().install(monkeypatch)


@pytest.fixture
def steps(monkeypatch):
    """Record the calls of the bootstrap and validation steps."""
    calls = []
    state = {"fail_bootstrap": None, "fail_validate": None}

    def bootstrap(cluster, build, options, config):
        calls.append(("bootstrap", cluster.name, options.installer.id, config))
        if state["fail_bootstrap"] == cluster.name:
            raise NodeError("cephadm bootstrap failed on node node1")

    def validate(cluster, options):
        calls.append(("validate", cluster.name))
        if state["fail_validate"] == cluster.name:
            raise NodeError("Validation of cluster failed")

    monkeypatch.setattr(d, "bootstrap_cluster", bootstrap)
    monkeypatch.setattr(d, "validate_cluster", validate)
    return calls, state


def topology(*names):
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


def deployer(tmp_path, names=("one",), custom=None, **kw):
    for name in ("conf.yaml", "os-conf.yaml"):
        (tmp_path / name).write_text("{}")
    inputs = RunInputs(
        provider="ocpvirt",
        topology=tmp_path / "conf.yaml",
        os_conf=tmp_path / "os-conf.yaml",
        output_cluster_conf=tmp_path / "out" / "cluster.yaml",
        env="my-vms",
    )
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    logger = log.setup_logger(run_dir, "debug", disable_console_log=True)
    prepared = PreparedRun(
        topology(*names), {"instance": {}}, {"registries": SECRET}, None
    )
    return d.ClusterDeployer(
        inputs,
        prepared,
        run_dir,
        logger,
        "RUN123",
        BUILD,
        custom or CustomOptions(),
        sleep_fn=lambda seconds: None,
        **kw,
    )


class TestRun:
    def test_provisions_bootstraps_and_validates(self, tmp_path, ssh, steps, capsys):
        calls, _ = steps
        assert deployer(tmp_path).run() == 0
        assert [c[0] for c in calls] == ["bootstrap", "validate"]
        assert calls[0][3] == {"registries": SECRET}
        assert (tmp_path / "out" / "cluster.yaml").is_file()
        out = capsys.readouterr().out
        assert "Deployed clusters:" in out
        assert "https://10.1.0.1:8443 (user admin)" in out
        assert SECRET not in out

    def test_every_cluster_in_order(self, tmp_path, ssh, steps):
        calls, _ = steps
        assert deployer(tmp_path, ("one", "two")).run() == 0
        assert [c[:2] for c in calls] == [
            ("bootstrap", "one"),
            ("validate", "one"),
            ("bootstrap", "two"),
            ("validate", "two"),
        ]

    def test_connections_are_closed(self, tmp_path, ssh, steps):
        assert deployer(tmp_path).run() == 0
        assert sorted(ssh.closed) == ["node1", "node2"]

    def test_dashboard_line_uses_the_options(self, tmp_path, ssh, steps, capsys):
        custom = CustomOptions(ssl_dashboard_port=9000, initial_dashboard_user="qe")
        assert deployer(tmp_path, custom=custom).run() == 0
        assert "https://10.1.0.1:9000 (user qe)" in capsys.readouterr().out

    def test_ipv6_dashboard_address_is_bracketed(self, tmp_path, ssh, steps, capsys):
        LAYOUT["one"][0]["ip_address"] = "2001:db8::1"
        try:
            assert deployer(tmp_path).run() == 0
        finally:
            LAYOUT["one"][0]["ip_address"] = "10.1.0.1"
        assert "https://[2001:db8::1]:8443 (user admin)" in capsys.readouterr().out

    def test_no_dashboard_line_when_skipped(self, tmp_path, ssh, steps, capsys):
        assert deployer(tmp_path, custom=CustomOptions(skip_dashboard=True)).run() == 0
        assert "Dashboard" not in capsys.readouterr().out


class TestFailures:
    def test_provisioning_failure_skips_the_bootstrap(
        self, tmp_path, ssh, steps, capsys
    ):
        calls, _ = steps
        FakeProvider.fail_on_cluster = "one"
        assert deployer(tmp_path).run() == 1
        assert calls == []
        assert "Provisioning failed" in capsys.readouterr().err

    def test_bootstrap_failure_keeps_the_systems(self, tmp_path, ssh, steps, capsys):
        calls, state = steps
        state["fail_bootstrap"] = "one"
        assert deployer(tmp_path).run() == 1
        assert [c[0] for c in calls] == ["bootstrap"]
        err = capsys.readouterr().err
        assert "Cluster deployment failed" in err and "NOT deleted" in err
        assert "RUN123" in err and "my-vms" in err
        assert str(tmp_path / "out" / "cluster.yaml") in err
        assert sorted(ssh.closed) == ["node1", "node2"]

    def test_validation_failure_stops_the_next_cluster(self, tmp_path, ssh, steps):
        calls, state = steps
        state["fail_validate"] = "one"
        assert deployer(tmp_path, ("one", "two")).run() == 1
        assert ("bootstrap", "two") not in [c[:2] for c in calls]

    def test_interrupt_is_reraised_and_connections_closed(
        self, tmp_path, ssh, monkeypatch, capsys
    ):
        def interrupted(*args, **kwargs):
            raise KeyboardInterrupt

        monkeypatch.setattr(d, "bootstrap_cluster", interrupted)
        with pytest.raises(KeyboardInterrupt):
            deployer(tmp_path).run()
        assert "interrupted" in capsys.readouterr().err
        assert sorted(ssh.closed) == ["node1", "node2"]
