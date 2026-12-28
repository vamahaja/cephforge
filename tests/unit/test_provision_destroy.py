"""Tests for cephforge.cli and cephforge.cli.provision.destroy."""

import pytest
import yaml

from cephforge import cli
from cephforge.cli import exit_codes
from cephforge.cli.provision import destroy
from cephforge.core import logger as log
from cephforge.core.exceptions import ValidationError

CLUSTER_CONF = {
    "apiVersion": "cephforge.io/v1alpha1",
    "kind": "Topology",
    "metadata": {"name": "test"},
    "spec": {"ceph-cluster": [{"name": "ceph", "nodes": {"node1": {"role": ["mon"]}}}]},
}


class FakeDestroyRunner:
    """Replaces ClusterDestroyer in cli.main()."""

    result = 0
    error = None
    instances = []

    def __init__(self, inputs, prepared, run_dir, logger, run_id=None, dry_run=False):
        self.inputs = inputs
        self.prepared = prepared
        self.run_dir = run_dir
        self.logger = logger
        self.run_id = run_id
        self.dry_run = dry_run
        FakeDestroyRunner.instances.append(self)

    def run(self):
        if FakeDestroyRunner.error:
            raise FakeDestroyRunner.error
        return FakeDestroyRunner.result


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """Use a temporary namespace directory and a fake destroyer."""
    ns_dir = tmp_path / "ocpvirt"
    ns_dir.mkdir()
    (ns_dir / "ns-one.yaml").write_text("{}")
    monkeypatch.setattr(destroy, "OCPVIRT_CONF_DIR", ns_dir)
    FakeDestroyRunner.result = 0
    FakeDestroyRunner.error = None
    FakeDestroyRunner.instances = []
    monkeypatch.setattr(destroy, "ClusterDestroyer", FakeDestroyRunner)
    yield
    log.close_handlers()


@pytest.fixture
def files(tmp_path):
    paths = {
        "conf": tmp_path / "conf.yaml",
        "cred": tmp_path / "cred.yaml",
    }
    paths["conf"].write_text(yaml.safe_dump(CLUSTER_CONF))
    paths["cred"].write_text("{}")
    return paths


def _argv(tmp_path, files, *extra, namespace=True):
    argv = [
        "provision",
        "destroy",
        "--topology",
        str(files["conf"]),
        "--provider",
        "ocpvirt",
        "--env",
        "my.vms",
        "--credentials",
        str(files["cred"]),
        "--log-dir",
        str(tmp_path / "logs"),
        "--disable-console-log",
    ]
    if namespace:
        argv += ["-c", "ocpvirt_namespace=ns-one"]
    return argv + list(extra)


class TestParser:
    def test_accepts_full_contract(self, tmp_path, files):
        args = cli.build_parser().parse_args(
            _argv(tmp_path, files, "-c", "a=1", "--dry-run", "--log-level", "debug")
        )
        assert args.provider == "ocpvirt"
        assert args.custom_config == ["ocpvirt_namespace=ns-one", "a=1"]
        assert args.dry_run is True
        assert args.log_level == "debug"


class TestValidation:
    def test_missing_required_args(self):
        with pytest.raises(SystemExit) as exc:
            cli.build_parser().parse_args(["provision", "destroy"])
        assert exc.value.code == exit_codes.EXIT_USAGE

    def test_missing_topology_file(self, tmp_path, files):
        args = cli.build_parser().parse_args(_argv(tmp_path, files))
        args.topology = tmp_path / "nonexistent.yaml"
        with pytest.raises(ValidationError) as exc:
            destroy.validate_inputs(args)
        assert "--topology" in str(exc.value)

    def test_invalid_env_name(self, tmp_path, files):
        args = cli.build_parser().parse_args(_argv(tmp_path, files))
        args.env = "!invalid!"
        with pytest.raises(ValidationError) as exc:
            destroy.validate_inputs(args)
        assert "--env" in str(exc.value)

    def test_ocpvirt_requires_namespace(self, tmp_path, files):
        args = cli.build_parser().parse_args(_argv(tmp_path, files, namespace=False))
        with pytest.raises(ValidationError) as exc:
            destroy.validate_inputs(args)
        assert "ocpvirt_namespace" in str(exc.value)

    def test_config_and_credentials_are_optional(self, tmp_path, files):
        argv = _argv(tmp_path, files)
        index = argv.index("--credentials")
        del argv[index : index + 2]
        inputs = destroy.validate_inputs(cli.build_parser().parse_args(argv))
        assert inputs.config is None
        assert inputs.credentials is None

    def test_config_and_credentials_are_passed_on(self, tmp_path, files):
        args = cli.build_parser().parse_args(
            _argv(tmp_path, files, "--config", str(files["cred"]))
        )
        inputs = destroy.validate_inputs(args)
        assert inputs.config == files["cred"]
        assert inputs.credentials == files["cred"]

    def test_config_resolved_from_env(self, tmp_path, files, monkeypatch):
        env_cfg = tmp_path / "env-config.yaml"
        env_cfg.write_text("{}")
        monkeypatch.setenv("CEPHFORGE_CONFIG", str(env_cfg))
        args = cli.build_parser().parse_args(_argv(tmp_path, files))
        inputs = destroy.validate_inputs(args)
        assert inputs.config == env_cfg

    def test_missing_config_file(self, tmp_path, files):
        args = cli.build_parser().parse_args(
            _argv(tmp_path, files, "--config", str(tmp_path / "none.yaml"))
        )
        with pytest.raises(ValidationError, match="--config"):
            destroy.validate_inputs(args)

    def test_missing_credentials_file(self, tmp_path, files):
        args = cli.build_parser().parse_args(_argv(tmp_path, files))
        args.credentials = tmp_path / "none.yaml"
        with pytest.raises(ValidationError, match="--credentials"):
            destroy.validate_inputs(args)


class TestRun:
    def test_successful_run(self, tmp_path, files):
        code = cli.main(_argv(tmp_path, files))
        assert code == exit_codes.EXIT_OK
        assert len(FakeDestroyRunner.instances) == 1
        assert FakeDestroyRunner.instances[0].dry_run is False

    def test_dry_run_flag_passed(self, tmp_path, files):
        code = cli.main(_argv(tmp_path, files, "--dry-run"))
        assert code == exit_codes.EXIT_OK
        assert len(FakeDestroyRunner.instances) == 1
        assert FakeDestroyRunner.instances[0].dry_run is True

    def test_validation_error_returns_exit_usage(self, tmp_path, files):
        code = cli.main(_argv(tmp_path, files, namespace=False))
        assert code == exit_codes.EXIT_USAGE

    def test_keyboard_interrupt_returns_exit_interrupted(self, tmp_path, files):
        FakeDestroyRunner.error = KeyboardInterrupt()
        code = cli.main(_argv(tmp_path, files))
        assert code == exit_codes.EXIT_INTERRUPTED
