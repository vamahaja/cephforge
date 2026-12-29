"""Tests for the ``cephforge cluster deploy`` command line."""

import pytest
import yaml

from cephforge import cli
from cephforge.cli import exit_codes
from cephforge.cli.cluster import deploy as cmd
from cephforge.cluster.build import ResolvedBuild
from cephforge.core import logger as log
from cephforge.core.exceptions import ValidationError

TOPOLOGY = {
    "apiVersion": "cephforge.io/v1alpha1",
    "kind": "Topology",
    "metadata": {"name": "test"},
    "spec": {"ceph-cluster": [{"name": "ceph", "nodes": {"node1": {"role": ["mon"]}}}]},
}
OS_CONF = {"id": "rhel", "version_id": 9.9, "instance": {"create": {"image-name": "i"}}}
REPO = "https://repo.invalid/ceph"
IMAGE = "registry.invalid/ceph/ceph:1"


class FakeDeployer:
    """Replaces ClusterDeployer in the command."""

    result = 0
    instances = []

    def __init__(
        self, inputs, prepared, run_dir, logger, run_id, build, custom, **kwargs
    ):
        self.inputs, self.build, self.custom = inputs, build, custom
        self.kwargs = kwargs
        FakeDeployer.instances.append(self)

    def run(self):
        return FakeDeployer.result


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    FakeDeployer.result, FakeDeployer.instances = 0, []
    monkeypatch.setattr(cmd, "ClusterDeployer", FakeDeployer)
    yield
    log.close_handlers()


@pytest.fixture
def argv(tmp_path):
    (tmp_path / "topology.yaml").write_text(yaml.safe_dump(TOPOLOGY))
    (tmp_path / "os.yaml").write_text(yaml.safe_dump(OS_CONF))
    (tmp_path / "cred.yaml").write_text("{}")
    return [
        "cluster",
        "deploy",
        "--topology",
        str(tmp_path / "topology.yaml"),
        "--provider",
        "ibmc",
        "--output-cluster-conf",
        str(tmp_path / "out" / "cluster.yaml"),
        "--os-conf",
        str(tmp_path / "os.yaml"),
        "--env",
        "my-env",
        "--credentials",
        str(tmp_path / "cred.yaml"),
        "--log-dir",
        str(tmp_path / "logs"),
        "--disable-console-log",
    ]


class TestParser:
    def test_help(self, capsys):
        assert cli.main(["cluster", "deploy", "--help"]) == 0
        out = capsys.readouterr().out
        for option in (
            "--topology",
            "--flavor",
            "--release",
            "--build",
            "--datacenter",
            "--ceph-repo-url",
            "--ceph-base-image",
            "--repo-mode",
        ):
            assert option in out

    def test_flavor_default_and_choices(self, argv):
        parser = cli.build_parser()
        assert parser.parse_args(argv).flavor == "redhat"
        assert parser.parse_args([*argv, "--flavor", "ibm"]).flavor == "ibm"
        assert cli.main([*argv, "--flavor", "rhceph"]) == exit_codes.EXIT_USAGE

    def test_tool_is_registered(self, capsys):
        assert cli.main(["--help"]) == 0
        assert "cluster" in capsys.readouterr().out


class TestRun:
    def test_deploys_with_the_direct_overrides(self, argv):
        argv += ["--ceph-repo-url", REPO, "--ceph-base-image", IMAGE]
        assert cli.main(argv) == 0
        deployer = FakeDeployer.instances[0]
        assert deployer.build.ceph_repo_url == REPO
        assert deployer.build.ceph_base_image == IMAGE
        assert deployer.build.flavor == "redhat"
        assert deployer.kwargs["prereq_plan"].os_key == "rhel-9"

    def test_custom_options_are_parsed(self, argv):
        argv += ["--ceph-repo-url", REPO, "--ceph-base-image", IMAGE]
        argv += ["-c", "cluster_network=10.1.2.3/24", "-c", "skip_dashboard=yes"]
        assert cli.main(argv) == 0
        custom = FakeDeployer.instances[0].custom
        assert custom.cluster_network == "10.1.2.0/24"
        assert custom.skip_dashboard is True

    def test_exit_code_of_the_deployer(self, argv):
        FakeDeployer.result = 1
        argv += ["--ceph-repo-url", REPO, "--ceph-base-image", IMAGE]
        assert cli.main(argv) == exit_codes.EXIT_FAILURE

    def test_manifest_values_are_required_without_overrides(self, argv, capsys):
        assert cli.main(argv) == exit_codes.EXIT_USAGE
        assert "--release and --build" in capsys.readouterr().err
        assert FakeDeployer.instances == []

    def test_insecure_repository_url_is_refused(self, argv, capsys):
        argv += ["--ceph-repo-url", "http://repo.invalid/x", "--ceph-base-image", IMAGE]
        assert cli.main(argv) == exit_codes.EXIT_USAGE
        assert "https" in capsys.readouterr().err
        assert FakeDeployer.instances == []

    @pytest.mark.parametrize(
        "custom",
        ["ssl_dashboard_port=0", "fsid=nope", "cluster_network=bad"],
    )
    def test_invalid_custom_values_are_refused_before_deploying(self, argv, custom):
        argv += ["--ceph-repo-url", REPO, "--ceph-base-image", IMAGE, "-c", custom]
        assert cli.main(argv) == exit_codes.EXIT_USAGE
        assert FakeDeployer.instances == []

    def test_manifest_build_is_resolved_before_deploying(
        self, argv, monkeypatch, capsys
    ):
        def no_build(*args, **kwargs):
            raise ValidationError("2 builds match flavor=redhat: 9.1/nightly, 9.1/z1")

        monkeypatch.setattr(cmd, "resolve_build", no_build)
        argv += ["--release", "9.1", "--build", "latest"]
        assert cli.main(argv) == exit_codes.EXIT_USAGE
        assert "9.1/nightly" in capsys.readouterr().err
        assert FakeDeployer.instances == []

    def test_manifest_settings_of_the_credentials_file_are_used(
        self, argv, tmp_path, monkeypatch
    ):
        (tmp_path / "cred.yaml").write_text(
            yaml.safe_dump({"manifest": {"ref": "from-credentials"}})
        )
        seen = []

        def fake_resolve(inputs, os_key, config=None, session=None):
            seen.append(config)
            return ResolvedBuild(
                flavor="redhat",
                release="9.1",
                ceph_repo_url=REPO,
                ceph_base_image=IMAGE,
            )

        monkeypatch.setattr(cmd, "resolve_build", fake_resolve)
        argv += ["--release", "9.1", "--build", "latest"]
        assert cli.main(argv) == 0
        assert seen[0]["manifest"] == {"ref": "from-credentials"}

    def test_malformed_repository_url_is_a_usage_error(self, argv):
        argv += [
            "--ceph-repo-url",
            "https://[repo.invalid/x",
            "--ceph-base-image",
            IMAGE,
        ]
        assert cli.main(argv) == exit_codes.EXIT_USAGE
        assert FakeDeployer.instances == []

    def test_mon_ip_other_than_the_installer_is_refused(self, argv, tmp_path):
        topology = dict(TOPOLOGY)
        topology["spec"] = {
            "ceph-cluster": [
                {
                    "name": "ceph",
                    "ceph": {"bootstrap": {"installer": "node1", "mon-ip": "node2"}},
                    "nodes": {"node1": {"role": ["mon"]}, "node2": {"role": ["mon"]}},
                }
            ]
        }
        (tmp_path / "topology.yaml").write_text(yaml.safe_dump(topology))
        argv += ["--ceph-repo-url", REPO, "--ceph-base-image", IMAGE]
        assert cli.main(argv) == exit_codes.EXIT_USAGE
        assert FakeDeployer.instances == []

    def test_topology_without_installer_is_refused(self, argv, tmp_path):
        topology = dict(TOPOLOGY)
        topology["spec"] = {
            "ceph-cluster": [{"name": "ceph", "nodes": {"node1": {"role": ["osd"]}}}]
        }
        (tmp_path / "topology.yaml").write_text(yaml.safe_dump(topology))
        argv += ["--ceph-repo-url", REPO, "--ceph-base-image", IMAGE]
        assert cli.main(argv) == exit_codes.EXIT_USAGE
        assert FakeDeployer.instances == []
