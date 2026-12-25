"""Tests for cephforge.cli and cephforge.cli.provision.up."""

import stat
from pathlib import Path

import pytest
import yaml

from cephforge import cli
from cephforge.cli import exit_codes
from cephforge.cli.provision import common, up
from cephforge.core import logger as log
from cephforge.core.exceptions import NodeError, ValidationError
from cephforge.providers import factory
from cephforge.providers.provisioner import Provisioner as RealProvisioner
from tests.unit.provision_fakes import KEY_PATH, FakeProvider, FakeSSH, reset_provider

CLUSTER_CONF = {
    "apiVersion": "cephforge.io/v1alpha1",
    "kind": "Topology",
    "metadata": {"name": "test"},
    "spec": {"ceph-cluster": [{"name": "ceph", "nodes": {"node1": {"role": ["mon"]}}}]},
}
VM_CONF = {
    "id": "rhel",
    "version_id": 9.9,
    "instance": {"create": {"image-name": "img"}},
}


class FakeRunner:
    """Replaces Provisioner in cli.main()."""

    result = 0
    error = None
    instances = []

    def __init__(
        self, inputs, prepared, run_dir, logger, run_id=None, prereq_plan=None
    ):
        self.inputs, self.prepared, self.run_dir = inputs, prepared, run_dir
        self.logger, self.run_id = logger, run_id
        self.prereq_plan = prereq_plan
        FakeRunner.instances.append(self)

    def run(self):
        if FakeRunner.error:
            raise FakeRunner.error
        return FakeRunner.result


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """Use a temporary namespace directory and a fake provisioner."""
    ns_dir = tmp_path / "ocpvirt"
    ns_dir.mkdir()
    (ns_dir / "ns-one.yaml").write_text("{}")
    monkeypatch.setattr(up, "OCPVIRT_CONF_DIR", ns_dir)
    FakeRunner.result, FakeRunner.error, FakeRunner.instances = 0, None, []
    monkeypatch.setattr(up, "Provisioner", FakeRunner)
    yield
    log.close_handlers()


@pytest.fixture
def files(tmp_path):
    paths = {
        "conf": tmp_path / "conf.yaml",
        "os_conf": tmp_path / "os-conf.yaml",
        "cred": tmp_path / "cred.yaml",
    }
    paths["conf"].write_text(yaml.safe_dump(CLUSTER_CONF))
    paths["os_conf"].write_text(yaml.safe_dump(VM_CONF))
    paths["cred"].write_text("{}")
    return paths


def _argv(tmp_path, files, *extra, namespace=True):
    argv = [
        "provision",
        "up",
        "--topology",
        str(files["conf"]),
        "--provider",
        "ocpvirt",
        "--output-cluster-conf",
        str(tmp_path / "out" / "cluster.yaml"),
        "--os-conf",
        str(files["os_conf"]),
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


def _replace(argv, option, value):
    argv[argv.index(option) + 1] = value
    return argv


class TestParser:
    def test_accepts_full_contract(self, tmp_path, files):
        args = cli.build_parser().parse_args(
            _argv(tmp_path, files, "-c", "a=1", "--log-level", "debug")
        )
        assert args.provider == "ocpvirt"
        assert args.custom_config == ["ocpvirt_namespace=ns-one", "a=1"]
        assert args.log_level == "debug"
        assert args.disable_console_log is True

    def test_defaults(self, tmp_path, files):
        argv = _argv(tmp_path, files)
        argv.remove("--disable-console-log")
        args = cli.build_parser().parse_args(argv)
        assert args.log_level == "info"
        assert args.disable_console_log is False

    @pytest.mark.parametrize(
        "option",
        [
            "--topology",
            "--provider",
            "--output-cluster-conf",
            "--os-conf",
            "--env",
        ],
    )
    def test_required_options(self, tmp_path, files, option, capsys):
        argv = _argv(tmp_path, files)
        index = argv.index(option)
        del argv[index : index + 2]
        with pytest.raises(SystemExit) as exit_info:
            cli.build_parser().parse_args(argv)
        assert exit_info.value.code == 2
        assert option in capsys.readouterr().err

    def test_config_and_credentials_are_optional(self, tmp_path, files):
        argv = _argv(tmp_path, files)
        index = argv.index("--credentials")
        del argv[index : index + 2]
        args = cli.build_parser().parse_args(argv)
        assert args.config is None
        assert args.credentials is None

    def test_accepts_config(self, tmp_path, files):
        args = cli.build_parser().parse_args(
            _argv(tmp_path, files, "--config", str(files["cred"]))
        )
        assert args.config == str(files["cred"])

    @pytest.mark.parametrize("provider", ["aws", "unknown"])
    def test_unsupported_clouds_rejected(self, tmp_path, files, provider):
        argv = _replace(_argv(tmp_path, files), "--provider", provider)
        with pytest.raises(SystemExit) as exit_info:
            cli.build_parser().parse_args(argv)
        assert exit_info.value.code == 2

    @pytest.mark.parametrize("value", ["novalue", "=x", "bad key=1"])
    def test_custom_config_format_checked_without_echo(
        self, tmp_path, files, value, capsys
    ):
        with pytest.raises(SystemExit) as exit_info:
            cli.build_parser().parse_args(
                _argv(tmp_path, files, "--custom-config", value)
            )
        assert exit_info.value.code == 2
        err = capsys.readouterr().err
        assert "KEY=VALUE" in err
        assert value not in err.split("error:")[1]

    def test_bad_log_level(self, tmp_path, files):
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(
                _argv(tmp_path, files, "--log-level", "trace")
            )


class TestValidateInputs:
    @staticmethod
    def validate(tmp_path, files, *extra, **kwargs):
        argv = _argv(tmp_path, files, *extra, **kwargs)
        return up.validate_inputs(cli.build_parser().parse_args(argv))

    def test_valid_inputs(self, tmp_path, files):
        inputs = self.validate(tmp_path, files)

        assert inputs.provider == "ocpvirt"
        assert inputs.env == "my-vms"
        assert inputs.topology == files["conf"]
        assert inputs.os_conf == files["os_conf"]
        assert inputs.config is None
        assert inputs.credentials == files["cred"]
        assert inputs.custom_config == {"ocpvirt_namespace": "ns-one"}

    def test_config_and_credentials_may_both_be_omitted(self, tmp_path, files):
        argv = _argv(tmp_path, files)
        index = argv.index("--credentials")
        del argv[index : index + 2]
        inputs = up.validate_inputs(cli.build_parser().parse_args(argv))
        assert inputs.config is None
        assert inputs.credentials is None

    def test_config_is_passed_on(self, tmp_path, files):
        inputs = self.validate(tmp_path, files, "--config", str(files["cred"]))
        assert inputs.config == files["cred"]

    def test_config_resolved_from_env_or_home(self, tmp_path, files, monkeypatch):
        env_cfg = tmp_path / "env-config.yaml"
        env_cfg.write_text("{}")
        monkeypatch.setenv("CEPHFORGE_CONFIG", str(env_cfg))
        inputs = self.validate(tmp_path, files)
        assert inputs.config == env_cfg

    def test_output_cluster_conf_same_as_env_config(self, tmp_path, files, monkeypatch):
        env_cfg = tmp_path / "env-config.yaml"
        env_cfg.write_text("{}")
        monkeypatch.setenv("CEPHFORGE_CONFIG", str(env_cfg))
        argv = _replace(_argv(tmp_path, files), "--output-cluster-conf", str(env_cfg))
        with pytest.raises(ValidationError, match="same file as --config"):
            up.validate_inputs(cli.build_parser().parse_args(argv))

    def test_use_ipv6_default_and_value(self, tmp_path, files):
        assert self.validate(tmp_path, files).use_ipv6 is False
        assert self.validate(tmp_path, files, "-c", "use_ipv6=yes").use_ipv6 is True

    def test_image_default_and_value(self, tmp_path, files):
        assert self.validate(tmp_path, files).image is None
        assert self.validate(tmp_path, files, "--image", "img-1").image == "img-1"

    @pytest.mark.parametrize("image", ["RHEL-9", "0", "000"])
    def test_onecloud_image_must_be_positive_numeric(self, tmp_path, files, image):
        argv = _replace(_argv(tmp_path, files), "--provider", "onecloud")
        argv += ["--image", image]
        with pytest.raises(ValidationError, match="positive numeric image id"):
            up.validate_inputs(cli.build_parser().parse_args(argv))
        argv[-1] = "536"
        args = cli.build_parser().parse_args(argv)
        assert up.validate_inputs(args).image == "536"

    @pytest.mark.parametrize("image", ["a b", "a;b", "$(x)", "_x", "@x", ""])
    def test_image_charset(self, tmp_path, files, image):
        with pytest.raises(ValidationError, match="--image"):
            self.validate(tmp_path, files, "--image", image)

    @pytest.mark.parametrize(
        "image",
        [
            "rhel-9.4",
            "quay.io/team/image:1.0",
            "docker://quay.io/team/image@sha256:" + "a" * 64,
            "quay.io/team/image@sha256:" + "a" * 64,
            "https://example.com/images/rhel-9.qcow2",
            "datasource://ns/rhel9",
        ],
    )
    def test_image_references_are_accepted(self, tmp_path, files, image):
        assert self.validate(tmp_path, files, "--image", image).image == image

    def test_onecloud_rejects_a_digest_reference(self, tmp_path, files):
        argv = _replace(_argv(tmp_path, files), "--provider", "onecloud")
        argv += ["--image", "quay.io/team/image@sha256:" + "a" * 64]
        with pytest.raises(ValidationError, match="positive numeric image id"):
            up.validate_inputs(cli.build_parser().parse_args(argv))

    def test_output_dir_need_not_exist(self, tmp_path, files):
        assert not (tmp_path / "out").exists()
        self.validate(tmp_path, files)
        assert not (tmp_path / "out").exists()

    @pytest.mark.parametrize(
        ("target", "option"),
        [
            ("conf", "--topology"),
            ("os_conf", "--os-conf"),
            ("cred", "--credentials"),
            ("cred", "--config"),
        ],
    )
    def test_output_cluster_conf_same_as_an_input(
        self, tmp_path, files, target, option
    ):
        argv = _replace(
            _argv(tmp_path, files), "--output-cluster-conf", str(files[target])
        )
        if option == "--config":
            argv = ["--config" if a == "--credentials" else a for a in argv]
        with pytest.raises(ValidationError, match=f"same file as {option}"):
            up.validate_inputs(cli.build_parser().parse_args(argv))

    def test_output_cluster_conf_same_as_an_input_symlink(self, tmp_path, files):
        link = tmp_path / "link.yaml"
        link.symlink_to(files["conf"])
        argv = _replace(_argv(tmp_path, files), "--output-cluster-conf", str(link))
        with pytest.raises(ValidationError, match="same file as --topology"):
            up.validate_inputs(cli.build_parser().parse_args(argv))

    def test_output_cluster_conf_is_directory(self, tmp_path, files):
        argv = _replace(_argv(tmp_path, files), "--output-cluster-conf", str(tmp_path))
        with pytest.raises(ValidationError, match="not a directory"):
            up.validate_inputs(cli.build_parser().parse_args(argv))

    def test_output_dir_not_writable(self, tmp_path, files, monkeypatch):
        monkeypatch.setattr(common.os, "access", lambda *a, **k: False)
        with pytest.raises(ValidationError, match="not writable"):
            self.validate(tmp_path, files)

    def test_output_dir_under_a_file(self, tmp_path, files):
        target = files["cred"] / "sub" / "out.yaml"
        argv = _replace(_argv(tmp_path, files), "--output-cluster-conf", str(target))
        with pytest.raises(ValidationError, match="not writable"):
            up.validate_inputs(cli.build_parser().parse_args(argv))

    @pytest.mark.parametrize("option", ["--topology", "--os-conf", "--credentials"])
    def test_missing_input_file(self, tmp_path, files, option):
        argv = _replace(_argv(tmp_path, files), option, str(tmp_path / "none.yaml"))
        with pytest.raises(ValidationError, match=option):
            up.validate_inputs(cli.build_parser().parse_args(argv))

    def test_missing_config_file(self, tmp_path, files):
        argv = _argv(tmp_path, files, "--config", str(tmp_path / "none.yaml"))
        with pytest.raises(ValidationError, match="--config"):
            up.validate_inputs(cli.build_parser().parse_args(argv))

    @pytest.mark.parametrize("name", ["", ".", "_x", "a b", "a/b", "x" * 64])
    def test_instances_name_rejected(self, tmp_path, files, name):
        argv = _replace(_argv(tmp_path, files), "--env", name)
        with pytest.raises(ValidationError, match="--env"):
            up.validate_inputs(cli.build_parser().parse_args(argv))

    def test_ocpvirt_requires_namespace(self, tmp_path, files):
        with pytest.raises(ValidationError, match="ocpvirt_namespace"):
            self.validate(tmp_path, files, namespace=False)

    def test_ocpvirt_namespace_file_must_exist(self, tmp_path, files):
        with pytest.raises(ValidationError, match="not found"):
            self.validate(tmp_path, files, "-c", "ocpvirt_namespace=missing")

    @pytest.mark.parametrize(
        "namespace",
        ["../ns-one", "..", "a/b", "/etc/passwd", ".hidden", "ns one", "x" * 64],
    )
    def test_ocpvirt_namespace_traversal_rejected(self, tmp_path, files, namespace):
        outside = tmp_path / "ns-one.yaml"
        outside.write_text("{}")  # would be found by a naive os.path.join
        with pytest.raises(ValidationError, match="ocpvirt_namespace may only contain"):
            self.validate(
                tmp_path, files, "-c", f"ocpvirt_namespace={namespace}", namespace=False
            )


class TestSshOptions:
    PUB_KEY = "ssh-ed25519 AAAAplaceholder test@example.invalid"

    @staticmethod
    def key_pair(tmp_path):
        private = tmp_path / "id_test"
        private.write_text("private")
        Path(f"{private}.pub").write_text(TestSshOptions.PUB_KEY)
        return private

    def test_defaults(self, tmp_path, files):
        args = cli.build_parser().parse_args(_argv(tmp_path, files))
        assert args.ssh_private_key is None and args.ssh_pub_key is None
        assert args.strict_host_key_checking is False
        inputs = up.validate_inputs(args)
        assert inputs.ssh_private_key is None and inputs.ssh_pub_key is None
        assert inputs.strict_host_key_checking is False

    def test_private_key_selects_the_public_key_next_to_it(self, tmp_path, files):
        private = self.key_pair(tmp_path)
        argv = _argv(
            tmp_path,
            files,
            "--ssh-private-key",
            str(private),
            "--strict-host-key-checking",
        )
        inputs = up.validate_inputs(cli.build_parser().parse_args(argv))
        assert inputs.ssh_private_key == private
        assert inputs.ssh_pub_key == Path(f"{private}.pub")
        assert inputs.strict_host_key_checking is True

    def test_missing_private_key(self, tmp_path, files):
        argv = _argv(tmp_path, files, "--ssh-private-key", str(tmp_path / "none"))
        with pytest.raises(ValidationError, match="--ssh-private-key"):
            up.validate_inputs(cli.build_parser().parse_args(argv))

    def test_missing_public_key(self, tmp_path, files):
        private = tmp_path / "id_test"
        private.write_text("private")
        argv = _argv(tmp_path, files, "--ssh-private-key", str(private))
        with pytest.raises(ValidationError, match="public key"):
            up.validate_inputs(cli.build_parser().parse_args(argv))

    def test_public_key_is_authorized_in_the_vm_conf(self, tmp_path, files):
        private = self.key_pair(tmp_path)
        argv = _argv(tmp_path, files, "--ssh-private-key", str(private))
        assert cli.main(argv) == exit_codes.EXIT_OK
        prepared = FakeRunner.instances[0].prepared
        assert prepared.ssh_pub_key == self.PUB_KEY
        setup = yaml.safe_load(prepared.os_conf["instance"]["setup"])
        users = {user["name"]: user for user in setup["users"]}
        assert self.PUB_KEY in users["cephuser"]["ssh-authorized-keys"]
        assert self.PUB_KEY in users["root"]["ssh-authorized-keys"]

    def test_vm_conf_is_untouched_without_ssh_options(self, tmp_path, files):
        assert cli.main(_argv(tmp_path, files)) == exit_codes.EXIT_OK
        prepared = FakeRunner.instances[0].prepared
        assert prepared.ssh_pub_key is None
        assert prepared.os_conf == VM_CONF

    def test_cluster_vm_conf_copy_is_written_to_the_run_dir(self, tmp_path, files):
        private = self.key_pair(tmp_path)
        cluster_vm_conf = tmp_path / "cluster-vm.yaml"
        cluster_vm_conf.write_text(yaml.safe_dump(VM_CONF))
        conf = yaml.safe_load(files["conf"].read_text())
        conf["spec"]["ceph-cluster"][0]["vm-conf"] = str(cluster_vm_conf)
        files["conf"].write_text(yaml.safe_dump(conf))
        argv = _argv(tmp_path, files, "--ssh-private-key", str(private))
        assert cli.main(argv) == exit_codes.EXIT_OK
        copy = FakeRunner.instances[0].prepared.topology["spec"]["ceph-cluster"][0][
            "vm-conf"
        ]
        assert Path(copy).parent == tmp_path / "logs"
        assert stat.S_IMODE(Path(copy).stat().st_mode) == 0o600
        assert self.PUB_KEY in Path(copy).read_text()
        assert self.PUB_KEY not in cluster_vm_conf.read_text()


class TestEndToEnd:
    """main() with the real Provisioner, a fake provider and fake SSH."""

    @pytest.fixture
    def e2e(self, monkeypatch):
        reset_provider(
            layout={
                "ceph": [
                    {
                        "node_id": "node1",
                        "ip_address": "10.1.0.1",
                        "roles": ["mon", "mgr", "installer"],
                    },
                    {
                        "node_id": "node2",
                        "ip_address": "10.1.0.2",
                        "roles": ["osd"],
                        "volumes": 2,
                    },
                    {
                        "node_id": "node3",
                        "ip_address": "10.1.0.3",
                        "roles": ["client"],
                    },
                ]
            }
        )
        monkeypatch.setitem(factory._REGISTRY, "ocpvirt", FakeProvider)
        ssh = FakeSSH().install(monkeypatch)
        ssh.disks = {"node2": ["/dev/vdb", "/dev/vdc"]}
        sleeps = []
        monkeypatch.setattr(
            up,
            "Provisioner",
            lambda *a, **k: RealProvisioner(*a, sleep_fn=sleeps.append, **k),
        )
        yield ssh, sleeps
        reset_provider()

    def test_output_cluster_conf_is_written(self, tmp_path, files, e2e, capsys):
        ssh, sleeps = e2e
        assert cli.main(_argv(tmp_path, files)) == exit_codes.EXIT_OK

        store = tmp_path / "out" / "cluster.yaml"
        text = store.read_text()
        assert text.startswith("# Generated by cephforge (run id ")
        assert stat.S_IMODE(store.stat().st_mode) == 0o600

        data = yaml.safe_load(text)
        assert list(data) == ["apiVersion", "kind", "metadata", "spec"]
        assert data["apiVersion"] == "cephforge.io/v1alpha1"
        assert data["kind"] == "ClusterConfig"
        assert data["metadata"]["provider"] == "ocpvirt"
        (cluster,) = data["spec"]["ceph-cluster"]
        assert list(cluster) == ["name", "networks", "nodes"]
        assert cluster["networks"] == {"public": ["10.1.0.0/24"]}
        assert list(cluster["nodes"]) == ["node1", "node2", "node3"]
        for node in cluster["nodes"].values():
            assert node["root-private-key"] == KEY_PATH
            assert "pool" not in node["role"]
        assert cluster["nodes"]["node1"]["role"] == ["mon", "mgr", "installer"]
        assert cluster["nodes"]["node2"]["volumes"] == ["/dev/vdb", "/dev/vdc"]
        assert "volumes" not in cluster["nodes"]["node1"]

        assert sleeps[0] == 15
        assert sorted(set(ssh.closed)) == ["node1", "node2", "node3"]
        out = capsys.readouterr().out
        assert "Provisioned systems:" in out and str(store) in out
        assert KEY_PATH not in out

    def test_provider_failure_returns_1_and_writes_no_file(
        self, tmp_path, files, e2e, capsys
    ):
        FakeProvider.fail_on_cluster = "ceph"
        assert cli.main(_argv(tmp_path, files)) == exit_codes.EXIT_FAILURE
        assert not (tmp_path / "out" / "cluster.yaml").exists()
        assert "Provisioning failed" in capsys.readouterr().err

    def test_ssh_failure_returns_1_and_writes_no_file(
        self, tmp_path, files, e2e, capsys
    ):
        ssh, _ = e2e
        ssh.connect_fail = {"node2": "refused"}
        assert cli.main(_argv(tmp_path, files)) == exit_codes.EXIT_FAILURE
        err = capsys.readouterr().err
        assert "NOT deleted" in err and "node2" in err
        assert not (tmp_path / "out" / "cluster.yaml").exists()


class TestMain:
    def test_runs_provisioner_with_prepared_data(self, tmp_path, files):
        assert cli.main(_argv(tmp_path, files)) == exit_codes.EXIT_OK

        runner = FakeRunner.instances[0]
        assert runner.inputs.provider == "ocpvirt"
        assert runner.prepared.topology["spec"]["ceph-cluster"][0]["name"] == "ceph"
        assert runner.prepared.os_conf == VM_CONF
        assert runner.prepared.credentials == {}
        assert runner.run_dir == tmp_path / "logs"
        assert len(runner.run_id) == 6
        log_file = tmp_path / "logs" / log.LOG_FILE_NAME
        assert f"Run id: {runner.run_id}" in log_file.read_text()

    def test_run_dir_and_log_file_are_private(self, tmp_path, files):
        assert cli.main(_argv(tmp_path, files)) == exit_codes.EXIT_OK
        logs = tmp_path / "logs"
        assert stat.S_IMODE(logs.stat().st_mode) == 0o700
        assert stat.S_IMODE((logs / log.LOG_FILE_NAME).stat().st_mode) == 0o600

    def test_disable_console_log_keeps_stderr_empty(self, tmp_path, files, capsys):
        assert cli.main(_argv(tmp_path, files)) == exit_codes.EXIT_OK
        assert capsys.readouterr().err == ""

    def test_log_level_filters_records(self, tmp_path, files):
        argv = _argv(tmp_path, files, "--log-level", "error")
        assert cli.main(argv) == exit_codes.EXIT_OK
        assert "Run id:" not in (tmp_path / "logs" / log.LOG_FILE_NAME).read_text()

    def test_provisioner_failure_exit_code_is_returned(self, tmp_path, files):
        FakeRunner.result = 1
        assert cli.main(_argv(tmp_path, files)) == exit_codes.EXIT_FAILURE

    def test_provisioner_validation_error_returns_2(self, tmp_path, files, capsys):
        FakeRunner.error = ValidationError("Bad credentials.")
        assert cli.main(_argv(tmp_path, files)) == exit_codes.EXIT_USAGE
        assert "Bad credentials." in capsys.readouterr().err

    def test_provisioner_cephforge_error_returns_1(self, tmp_path, files):
        FakeRunner.error = NodeError("boom")
        assert cli.main(_argv(tmp_path, files)) == exit_codes.EXIT_FAILURE
        assert "boom" in (tmp_path / "logs" / log.LOG_FILE_NAME).read_text()

    def test_unexpected_exception_returns_1_with_generic_message(
        self, tmp_path, files, capsys
    ):
        FakeRunner.error = RuntimeError("token=hunter2-secret leaked")
        argv = _argv(tmp_path, files, "--log-level", "debug")
        assert cli.main(argv) == exit_codes.EXIT_FAILURE

        err = capsys.readouterr().err
        assert "failed unexpectedly" in err and "cephforge.log" in err
        assert "Traceback" not in err
        assert "hunter2-secret" not in err
        log_text = (tmp_path / "logs" / log.LOG_FILE_NAME).read_text()
        assert "RuntimeError" in log_text
        assert "hunter2-secret" not in log_text

    def test_keyboard_interrupt_returns_130(self, tmp_path, files, capsys):
        FakeRunner.error = KeyboardInterrupt()
        assert cli.main(_argv(tmp_path, files)) == exit_codes.EXIT_INTERRUPTED
        err = capsys.readouterr().err
        assert "Interrupted" in err and "NOT deleted" in err

    def test_usage_error_returns_2_and_message_on_stderr(self, tmp_path, files, capsys):
        argv = _replace(
            _argv(tmp_path, files), "--topology", str(tmp_path / "none.yaml")
        )
        assert cli.main(argv) == exit_codes.EXIT_USAGE
        assert "--topology" in capsys.readouterr().err
        assert not (tmp_path / "logs").exists()

    def test_argparse_error_returns_2(self, capsys):
        assert (
            cli.main(["provision", "up", "--provider", "aws"]) == exit_codes.EXIT_USAGE
        )
        assert "usage:" in capsys.readouterr().err

    def test_flat_form_is_rejected(self, tmp_path, files, capsys):
        argv = _argv(tmp_path, files)[2:]
        assert cli.main(argv) == exit_codes.EXIT_USAGE
        assert "usage:" in capsys.readouterr().err

    def test_help_returns_0(self, capsys):
        assert cli.main(["provision", "up", "--help"]) == exit_codes.EXIT_OK
        assert "--topology" in capsys.readouterr().out

    def test_invalid_cluster_conf_returns_2_and_logs(self, tmp_path, files, capsys):
        files["conf"].write_text("globals: []\n")
        assert cli.main(_argv(tmp_path, files)) == exit_codes.EXIT_USAGE
        assert "apiVersion" in capsys.readouterr().err

    def test_invalid_utf8_cluster_conf_is_a_usage_error(self, tmp_path, files, capsys):
        files["conf"].write_bytes(b"globals: \xff\xfe\n")
        assert cli.main(_argv(tmp_path, files)) == exit_codes.EXIT_USAGE
        assert "--topology" in capsys.readouterr().err

    def test_invalid_vm_conf_is_a_usage_error(self, tmp_path, files, capsys):
        files["os_conf"].write_text("instance: {}\n")
        assert cli.main(_argv(tmp_path, files)) == exit_codes.EXIT_USAGE
        assert "create section" in capsys.readouterr().err

    def test_secrets_in_inputs_do_not_reach_output_or_log(
        self, tmp_path, files, capsys
    ):
        files["cred"].write_text("password: [unclosed-secret\n")
        assert cli.main(_argv(tmp_path, files)) == exit_codes.EXIT_USAGE
        assert "unclosed-secret" not in capsys.readouterr().err
        log_text = (tmp_path / "logs" / log.LOG_FILE_NAME).read_text()
        assert "unclosed-secret" not in log_text

    def test_unreadable_log_dir_fails_before_validation(self, tmp_path, files, capsys):
        blocker = tmp_path / "blocker"
        blocker.write_text("")
        argv = _replace(_argv(tmp_path, files), "--log-dir", str(blocker / "logs"))
        assert cli.main(argv) == exit_codes.EXIT_FAILURE
        assert "log directory" in capsys.readouterr().err

    def test_shipped_vm_conf_is_accepted(self, tmp_path, files):
        os_conf = Path(__file__).resolve().parents[2] / "conf/os/ocpvirt"
        argv = _replace(
            _argv(tmp_path, files),
            "--os-conf",
            str(os_conf / "rhel-9-latest.yaml"),
        )
        assert cli.main(argv) == exit_codes.EXIT_OK
