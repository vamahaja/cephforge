"""Tests for cephforge.cli.manifest: parser, the three examples and the output."""

import json

import pytest
import yaml

from cephforge import cli
from cephforge.cli import exit_codes
from cephforge.core import logger as log
from cephforge.manifest import client

TOKEN = "s3cr3t-token-value"

SQUID = """
nightly:
  version: 19.2.3-414
  repositories:
    default:
      centos-9: https://repo.invalid/squid
  images:
    ceph-base: quay.invalid/ceph:abc
"""
MAIN = """
nightly:
  version: 22.0.0-1
  repositories:
    default:
      centos-9: https://repo.invalid/main
      rocky-10: https://repo.invalid/main-rocky
  images:
    ceph-base: quay.invalid/ceph:def
"""


class Response:
    def __init__(self, status_code, text=""):
        self.status_code = status_code
        self.text = text


class FakeRequests:
    """Replaces ``requests`` in the client: serves squid and main only."""

    RequestException = client.requests.RequestException
    FILES = {"/ceph/squid.yaml": SQUID, "/ceph/main.yaml": MAIN}
    calls = []

    @classmethod
    def get(cls, url, **kwargs):
        cls.calls.append((url, kwargs))
        for suffix, text in cls.FILES.items():
            if url.endswith(suffix):
                return Response(200, text)
        return Response(404)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """No network and no user config file; restore the logger afterwards."""
    FakeRequests.calls = []
    monkeypatch.setattr(client, "requests", FakeRequests)
    monkeypatch.setenv("HOME", str(tmp_path))
    yield
    log.close_handlers()


def run_cli(argv, capsys):
    code = cli.main(["manifest", "list", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_help_lists_the_options(capsys):
    code = cli.main(["manifest", "list", "--help"])
    out = capsys.readouterr().out
    assert code == 0
    for option in (
        "--flavor",
        "--release",
        "--build",
        "--os",
        "--datacenter",
        "--output",
        "--summary",
        "--config",
    ):
        assert option in out
    assert "--details" not in out and "--platform" not in out and "--version" not in out


def test_manifest_tool_is_registered(capsys):
    assert cli.main(["manifest", "--help"]) == 0
    assert "list" in capsys.readouterr().out


def test_flavor_is_required(capsys):
    assert cli.main(["manifest", "list"]) == exit_codes.EXIT_USAGE


def test_unknown_flavor_is_a_usage_error(capsys):
    code = cli.main(["manifest", "list", "--flavor", "other"])
    assert code == exit_codes.EXIT_USAGE


def test_output_only_supports_json_and_yaml(capsys):
    code = cli.main(["manifest", "list", "--flavor", "community", "--output", "table"])
    assert code == exit_codes.EXIT_USAGE


def test_example_1_lists_all_community_builds(capsys):
    code, out, _ = run_cli(["--flavor", "community"], capsys)
    assert code == 0
    data = json.loads(out)
    assert [(r["release"], r["build"]) for r in data] == [
        ("main", "nightly"),
        ("squid", "nightly"),
    ]
    assert len(FakeRequests.calls) == 4


def test_example_2_lists_squid_builds(capsys):
    code, out, _ = run_cli(["--flavor", "community", "--release", "squid"], capsys)
    assert code == 0
    assert len(FakeRequests.calls) == 1
    (record,) = json.loads(out)
    assert record["release"] == "squid"
    assert record["ceph_version"] == "19.2.3-414"
    assert record["repositories"] == {
        "default": {"centos-9": "https://repo.invalid/squid"}
    }
    assert record["images"] == {"ceph-base": "quay.invalid/ceph:abc"}


def test_example_3_latest_squid_build(capsys):
    code, out, _ = run_cli(
        ["--flavor", "community", "--release", "squid", "--build", "latest"], capsys
    )
    assert code == 0
    (record,) = json.loads(out)
    assert record["build"] == "nightly"


def test_summary_leaves_out_repositories_and_images(capsys):
    _, out, _ = run_cli(
        ["--flavor", "community", "--release", "main", "--summary"], capsys
    )
    (record,) = json.loads(out)
    assert record == {
        "flavor": "community",
        "release": "main",
        "build": "nightly",
        "ceph_version": "22.0.0-1",
        "os": ["centos-9", "rocky-10"],
    }


def test_os_filter(capsys):
    _, out, _ = run_cli(
        ["--flavor", "community", "--release", "main", "--os", "rocky-10"], capsys
    )
    (record,) = json.loads(out)
    assert record["repositories"] == {
        "default": {"rocky-10": "https://repo.invalid/main-rocky"}
    }


def test_yaml_output(capsys):
    _, out, _ = run_cli(
        ["--flavor", "community", "--release", "squid", "--output", "yaml"], capsys
    )
    (record,) = yaml.safe_load(out)
    assert record["build"] == "nightly"


def test_no_match_prints_an_empty_list_and_a_note(capsys):
    code, out, err = run_cli(
        ["--flavor", "community", "--release", "squid", "--os", "rhel-11"], capsys
    )
    assert code == 0
    assert json.loads(out) == []
    assert "No builds found" in err


def test_missing_release_file_is_noted(capsys):
    code, out, err = run_cli(["--flavor", "community", "--release", "nope"], capsys)
    assert code == 0
    assert json.loads(out) == []
    assert "nope" in err


def test_invalid_filter_is_a_usage_error(capsys):
    code, out, err = run_cli(["--flavor", "community", "--release", "../x"], capsys)
    assert code == exit_codes.EXIT_USAGE
    assert out == ""
    assert err.startswith("error:")
    assert FakeRequests.calls == []


def test_http_failure_exits_with_failure(capsys, monkeypatch):
    monkeypatch.setattr(
        FakeRequests, "get", classmethod(lambda cls, url, **kw: Response(500))
    )
    code, out, err = run_cli(["--flavor", "community", "--release", "squid"], capsys)
    assert code == exit_codes.EXIT_FAILURE
    assert out == ""
    assert "500" in err


def test_config_file_changes_the_repository_and_adds_the_token(
    tmp_path, capsys, monkeypatch
):
    monkeypatch.setenv("MY_TOKEN", TOKEN)
    conf = tmp_path / "conf.yaml"
    conf.write_text(
        yaml.safe_dump(
            {
                "manifest": {
                    "url": "https://git.example.com/org/manifest",
                    "ref": "dev",
                    "token_env": "MY_TOKEN",
                }
            }
        )
    )
    code, out, err = run_cli(
        ["--flavor", "community", "--release", "squid", "--config", str(conf)], capsys
    )
    assert code == 0
    url, kwargs = FakeRequests.calls[0]
    assert url == "https://git.example.com/org/manifest/dev/ceph/squid.yaml"
    assert kwargs["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in out + err


def test_missing_token_variable_is_a_usage_error(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("MY_TOKEN", raising=False)
    conf = tmp_path / "conf.yaml"
    conf.write_text("manifest:\n  token_env: MY_TOKEN\n")
    code, _, err = run_cli(["--flavor", "ibm", "--config", str(conf)], capsys)
    assert code == exit_codes.EXIT_USAGE
    assert "MY_TOKEN" in err
    assert FakeRequests.calls == []


def test_missing_config_file_is_a_usage_error(tmp_path, capsys):
    code, _, err = run_cli(
        ["--flavor", "ibm", "--config", str(tmp_path / "absent.yaml")], capsys
    )
    assert code == exit_codes.EXIT_USAGE
    assert err.startswith("error:")


def test_default_config_file_in_home_is_used(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("CEPHFORGE_CONFIG", raising=False)
    (tmp_path / ".cephforge.yaml").write_text("manifest:\n  ref: dev\n")
    run_cli(["--flavor", "community", "--release", "squid"], capsys)
    assert "/dev/ceph/squid.yaml" in FakeRequests.calls[0][0]


def test_environment_config_file_beats_the_home_file(tmp_path, capsys, monkeypatch):
    (tmp_path / ".cephforge.yaml").write_text("manifest:\n  ref: home\n")
    env_file = tmp_path / "env.yaml"
    env_file.write_text("manifest:\n  ref: from-env\n")
    monkeypatch.setenv("CEPHFORGE_CONFIG", str(env_file))
    run_cli(["--flavor", "community", "--release", "squid"], capsys)
    assert "/from-env/ceph/squid.yaml" in FakeRequests.calls[0][0]


def test_config_option_beats_the_environment_config_file(tmp_path, capsys, monkeypatch):
    env_file = tmp_path / "env.yaml"
    env_file.write_text("manifest:\n  ref: from-env\n")
    monkeypatch.setenv("CEPHFORGE_CONFIG", str(env_file))
    conf = tmp_path / "conf.yaml"
    conf.write_text("manifest:\n  ref: from-cli\n")
    run_cli(
        ["--flavor", "community", "--release", "squid", "--config", str(conf)], capsys
    )
    assert "/from-cli/ceph/squid.yaml" in FakeRequests.calls[0][0]


def test_missing_environment_config_file_is_a_usage_error(
    tmp_path, capsys, monkeypatch
):
    monkeypatch.setenv("CEPHFORGE_CONFIG", str(tmp_path / "absent.yaml"))
    code, _, err = run_cli(["--flavor", "ibm"], capsys)
    assert code == exit_codes.EXIT_USAGE
    assert "CEPHFORGE_CONFIG" in err
    assert FakeRequests.calls == []


def test_direct_token_in_the_config_is_sent_and_never_printed(
    tmp_path, capsys, monkeypatch
):
    monkeypatch.delenv("CEPHFORGE_CONFIG", raising=False)
    conf = tmp_path / "conf.yaml"
    conf.write_text(f"manifest:\n  token: {TOKEN}\n")
    code, out, err = run_cli(
        ["--flavor", "community", "--release", "squid", "--config", str(conf)], capsys
    )
    assert code == 0
    assert FakeRequests.calls[0][1]["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in out + err


def test_token_never_reaches_the_debug_log(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("MY_TOKEN", TOKEN)
    conf = tmp_path / "conf.yaml"
    conf.write_text("manifest:\n  token_env: MY_TOKEN\n")
    _, out, err = run_cli(
        [
            "--flavor",
            "community",
            "--release",
            "squid",
            "--config",
            str(conf),
            "--log-level",
            "debug",
        ],
        capsys,
    )
    assert "Fetching" in err
    assert TOKEN not in out + err
