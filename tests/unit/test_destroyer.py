"""Tests for cephforge.providers.destroyer."""

import pytest

from cephforge.core import logger as log
from cephforge.core.config import PreparedRun, RunInputs
from cephforge.core.exceptions import ValidationError
from cephforge.providers import factory
from cephforge.providers.base import DestroyResult
from cephforge.providers.destroyer import ClusterDestroyer
from tests.unit.provision_fakes import FakeProvider, reset_provider


@pytest.fixture(autouse=True)
def _provider(monkeypatch):
    monkeypatch.setitem(factory._REGISTRY, "ibmc", FakeProvider)
    monkeypatch.setitem(factory._REGISTRY, "ocpvirt", FakeProvider)
    yield
    log.close_handlers()
    reset_provider()


def make_inputs(tmp_path, **kw):
    for name in ("conf.yaml", "cred.yaml"):
        (tmp_path / name).write_text("{}")
    values = dict(
        provider="ocpvirt",
        topology=tmp_path / "conf.yaml",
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


def make_destroyer(tmp_path, conf=None, dry_run=False, **kw):
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    logger = log.setup_logger(run_dir, "debug", disable_console_log=True)
    inputs = make_inputs(tmp_path, **kw)
    prepared = PreparedRun(conf or make_conf("ceph"), {}, {"token": "secret"}, None)
    return ClusterDestroyer(
        inputs,
        prepared,
        run_dir,
        logger,
        run_id="RUN123",
        dry_run=dry_run,
    )


class TestClusterDestroyer:
    def test_destroy_happy_path(self, tmp_path, capsys):
        d = make_destroyer(tmp_path)
        assert d.run() == 0
        captured = capsys.readouterr().out
        assert "Destroyed resources:" in captured
        assert "Cluster: ceph" in captured

    def test_dry_run_happy_path(self, tmp_path, capsys):
        d = make_destroyer(tmp_path, dry_run=True)
        assert d.run() == 0
        captured = capsys.readouterr().out
        assert "Dry run - matching resources to destroy:" in captured
        assert "Cluster: ceph" in captured

    def test_multi_cluster_topology(self, tmp_path, capsys):
        d = make_destroyer(tmp_path, conf=make_conf("ceph-a", "ceph-b"))
        assert d.run() == 0
        captured = capsys.readouterr().out
        assert "Cluster: ceph-a" in captured
        assert "Cluster: ceph-b" in captured

    def test_duplicate_cluster_name_fails(self, tmp_path, capsys):
        conf = {
            "apiVersion": "cephforge.io/v1alpha1",
            "kind": "Topology",
            "metadata": {"name": "dup"},
            "spec": {
                "ceph-cluster": [
                    {"name": "dup", "nodes": {"node1": {"role": ["mon"]}}},
                    {"name": "dup", "nodes": {"node1": {"role": ["mon"]}}},
                ]
            },
        }
        d = make_destroyer(tmp_path, conf=conf)
        assert d.run() == 1
        err = capsys.readouterr().err
        assert "Destruction failed: The cluster name 'dup' is used twice." in err

    def test_credential_error_fails(self, tmp_path, capsys):
        reset_provider(validate_error=ValidationError("Bad credentials."))
        d = make_destroyer(tmp_path)
        assert d.run() == 1
        err = capsys.readouterr().err
        assert "Destruction failed: Bad credentials." in err

    def test_destroy_summary_prints_resource_types(self, tmp_path, capsys, monkeypatch):
        def custom_destroy(
            self, cluster_conf, instances_name, custom_config, dry_run=False
        ):
            return DestroyResult(
                vms=["vm-1"],
                volumes=["vol-1"],
                dns_records=["dns-1"],
                secrets=["sec-1"],
            )

        monkeypatch.setattr(FakeProvider, "destroy_nodes", custom_destroy)
        d = make_destroyer(tmp_path)
        assert d.run() == 0
        out = capsys.readouterr().out
        assert "VMs / Instances:" in out
        assert "vm-1" in out
        assert "Volumes:" in out
        assert "vol-1" in out
        assert "DNS records:" in out
        assert "dns-1" in out
        assert "Secrets:" in out
        assert "sec-1" in out
