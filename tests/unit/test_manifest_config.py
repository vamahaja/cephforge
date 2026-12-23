"""Manifest configuration: defaults, validation and the token."""

import pytest

from cephforge.core.exceptions import ValidationError
from cephforge.manifest.config import (
    DEFAULT_REF,
    DEFAULT_URL,
    ManifestConfig,
    load_config,
    parse_config,
)
from cephforge.manifest.models import KNOWN_RELEASES

TOKEN = "s3cr3t-token-value"


def test_defaults_without_a_manifest_section():
    config = parse_config({})
    assert config.url == DEFAULT_URL
    assert config.ref == DEFAULT_REF
    assert config.token == ""
    assert config.releases_for("community") == KNOWN_RELEASES["community"]


def test_overrides_are_applied():
    config = parse_config(
        {
            "manifest": {
                "url": "https://git.example.com/org/manifest/",
                "ref": "feature/x",
                "token_env": "MY_TOKEN",
                "releases": {"community": ["squid", "main"]},
            }
        },
        environ={"MY_TOKEN": TOKEN},
    )
    assert config.url == "https://git.example.com/org/manifest"
    assert config.ref == "feature/x"
    assert config.token == TOKEN
    assert config.releases_for("community") == ("squid", "main")
    assert config.releases_for("ibm") == KNOWN_RELEASES["ibm"]


def test_direct_token_is_applied():
    config = parse_config(
        {
            "manifest": {
                "token": "direct-secret-token",
            }
        }
    )
    assert config.token == "direct-secret-token"


def test_empty_direct_token_is_rejected():
    with pytest.raises(ValidationError):
        parse_config({"manifest": {"token": "   "}})
    with pytest.raises(ValidationError):
        parse_config({"manifest": {"token": 123}})


def test_token_is_not_in_repr():
    assert TOKEN not in repr(ManifestConfig(token=TOKEN))


def test_missing_token_variable_names_the_variable_only():
    with pytest.raises(ValidationError) as exc:
        parse_config({"manifest": {"token_env": "MY_TOKEN"}}, environ={})
    assert "MY_TOKEN" in str(exc.value)


@pytest.mark.parametrize(
    "section",
    [
        {"url": "http://git.example.com/x"},
        {"url": "https://user:pw@git.example.com/x"},
        {"url": "https://git.example.com/x?a=b"},
        {"url": ""},
        {"url": 5},
        {"ref": "../etc"},
        {"ref": "a b"},
        {"ref": ""},
        {"token_env": "not valid"},
        {"token_env": 5},
        {"releases": ["squid"]},
        {"releases": {"unknown": ["squid"]}},
        {"releases": {"community": []}},
        {"releases": {"community": ["../squid"]}},
        {"releases": {"community": "squid"}},
        {"unknown": 1},
    ],
)
def test_invalid_values_are_rejected(section):
    with pytest.raises(ValidationError):
        parse_config({"manifest": section}, environ={"MY_TOKEN": TOKEN})


def test_credentials_in_the_url_are_not_echoed():
    with pytest.raises(ValidationError) as exc:
        parse_config({"manifest": {"url": "https://user:hunter2@git.example.com"}})
    assert "hunter2" not in str(exc.value)


def test_manifest_section_must_be_a_mapping():
    with pytest.raises(ValidationError):
        parse_config({"manifest": ["x"]})


def test_load_config_reads_the_given_file(tmp_path):
    path = tmp_path / "conf.yaml"
    path.write_text("manifest:\n  ref: dev\n", encoding="utf-8")
    assert load_config(path).ref == "dev"


def test_load_config_requires_the_given_file(tmp_path):
    with pytest.raises(ValidationError):
        load_config(tmp_path / "missing.yaml")


def test_load_config_uses_the_default_file_when_present(tmp_path):
    path = tmp_path / ".cephforge.yaml"
    path.write_text("manifest:\n  ref: dev\n", encoding="utf-8")
    assert load_config(default_file=path).ref == "dev"


def test_load_config_without_any_file_uses_defaults(tmp_path):
    config = load_config(default_file=tmp_path / "absent.yaml")
    assert config == ManifestConfig()


def test_load_config_uses_the_environment_variable_file(tmp_path):
    path = tmp_path / "env.yaml"
    path.write_text("manifest:\n  ref: from-env\n", encoding="utf-8")
    default = tmp_path / ".cephforge.yaml"
    default.write_text("manifest:\n  ref: from-home\n", encoding="utf-8")
    config = load_config(environ={"CEPHFORGE_CONFIG": str(path)}, default_file=default)
    assert config.ref == "from-env"


def test_load_config_given_file_wins_over_the_environment_variable(tmp_path):
    given = tmp_path / "given.yaml"
    given.write_text("manifest:\n  ref: from-cli\n", encoding="utf-8")
    env_file = tmp_path / "env.yaml"
    env_file.write_text("manifest:\n  ref: from-env\n", encoding="utf-8")
    config = load_config(given, environ={"CEPHFORGE_CONFIG": str(env_file)})
    assert config.ref == "from-cli"


def test_load_config_requires_the_environment_variable_file(tmp_path):
    environ = {"CEPHFORGE_CONFIG": str(tmp_path / "missing.yaml")}
    with pytest.raises(ValidationError, match="CEPHFORGE_CONFIG"):
        load_config(environ=environ, default_file=tmp_path / "absent.yaml")


def test_load_config_ignores_provider_sections_of_the_unified_schema(tmp_path):
    path = tmp_path / "unified.yaml"
    path.write_text(
        "provider:\n  ibmc:\n    api_key: placeholder\n"
        "subscription-manager:\n  cdn:\n    username: u\n"
        "manifest:\n  token: direct-token\n",
        encoding="utf-8",
    )
    config = load_config(path)
    assert config.token == "direct-token"
