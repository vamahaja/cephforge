"""Tests for cephforge.providers.onecloud.config."""

import pytest

from cephforge.core.exceptions import ValidationError
from cephforge.providers.onecloud.config import (
    OnecloudConfig,
    OnecloudCustomConfig,
    parse_id,
)
from tests.unit.onecloud_fakes import BASE_URL, PLACEHOLDER_TOKEN, make_cloud_cred


class TestCustomConfig:
    def test_defaults(self):
        custom = OnecloudCustomConfig.from_mapping(None)
        assert custom == OnecloudCustomConfig()

    def test_values(self):
        custom = OnecloudCustomConfig.from_mapping(
            {
                "onecloud_site": "tuc",
                "onecloud_project_id": "808",
                "onecloud_group_id": "2",
                "onecloud_vlan": "2231",
                "onecloud_image_id": "537",
                "onecloud_resources": "Large",
                "other": "ignored",
            }
        )
        assert custom == OnecloudCustomConfig("TUC", 808, 2, 2231, 537, "large")

    @pytest.mark.parametrize(
        "key,value",
        [
            ("onecloud_site", "T U C"),
            ("onecloud_project_id", "abc"),
            ("onecloud_group_id", "0"),
            ("onecloud_vlan", "-1"),
            ("onecloud_image_id", "1.5"),
            ("onecloud_resources", "a b"),
        ],
    )
    def test_invalid(self, key, value):
        with pytest.raises(ValidationError, match=key):
            OnecloudCustomConfig.from_mapping({key: value})


class TestParseId:
    @pytest.mark.parametrize("value", [1, "537", " 12 "])
    def test_valid(self, value):
        assert parse_id(value, "x") == int(value)

    @pytest.mark.parametrize("value", [True, 0, "0", -5, "a", 1.5, [1], 2**31])
    def test_invalid(self, value):
        with pytest.raises(ValidationError):
            parse_id(value, "x")


class TestFromSources:
    def test_valid(self):
        config = OnecloudConfig.from_sources(make_cloud_cred(), {})
        assert config.base_url == BASE_URL
        assert config.ssh_user == "onecloud-user"
        assert config.private_key_path == "/keys/id_test"
        assert config.bootstrap_key_path == "/keys/id_boot"
        assert config.site == "POK"

    def test_secrets_not_in_repr(self):
        text = repr(OnecloudConfig.from_sources(make_cloud_cred(), {}))
        assert PLACEHOLDER_TOKEN not in text
        assert "boot-pass-0000" not in text

    def test_base_url_trailing_slash_removed(self):
        cred = make_cloud_cred(base_url=BASE_URL + "/")
        assert OnecloudConfig.from_sources(cred, {}).base_url == BASE_URL

    def test_path_is_expanded(self, monkeypatch):
        monkeypatch.setenv("HOME", "/home/tester")
        cred = make_cloud_cred(private_key_path="~/.ssh/id")
        config = OnecloudConfig.from_sources(cred, {})
        assert config.private_key_path == "/home/tester/.ssh/id"

    def test_default_ssh_user(self):
        cred = make_cloud_cred()
        del cred["provider"]["onecloud"]["ssh_user"]
        assert OnecloudConfig.from_sources(cred, {}).ssh_user == "onecloud-user"

    def test_custom_config_wins_over_credentials(self):
        cred = make_cloud_cred(project_id=1, default_vlan=2, default_resources="small")
        config = OnecloudConfig.from_sources(
            cred,
            {
                "onecloud_site": "AUS",
                "onecloud_project_id": "9",
                "onecloud_vlan": "10",
                "onecloud_resources": "large",
            },
        )
        assert (config.site, config.project_id, config.vlan, config.resources) == (
            "AUS",
            9,
            10,
            "large",
        )

    def test_credential_defaults(self):
        cred = make_cloud_cred(
            project_id=5,
            group_id=3,
            default_vlan=4,
            default_image_id=6,
            default_resources="Medium",
            default_arch="S390X",
        )
        config = OnecloudConfig.from_sources(cred, {})
        assert (config.project_id, config.group_id, config.vlan) == (5, 3, 4)
        assert (config.image_id, config.resources, config.arch) == (
            6,
            "medium",
            "s390x",
        )

    @pytest.mark.parametrize("cred", [None, {}, {"provider": {}}, {"provider": []}])
    def test_missing_sections(self, cred):
        with pytest.raises(ValidationError):
            OnecloudConfig.from_sources(cred, {})

    def test_missing_credentials_section(self):
        with pytest.raises(ValidationError, match="provider.onecloud"):
            OnecloudConfig.from_sources({"provider": {"other": {}}}, {})

    def test_legacy_credentials_format_rejected(self):
        legacy = {
            "globals": {
                "onecloud-credentials": {
                    "api_key": PLACEHOLDER_TOKEN,
                    "base_url": BASE_URL,
                }
            }
        }
        with pytest.raises(ValidationError, match="provider"):
            OnecloudConfig.from_sources(legacy, {})

    @pytest.mark.parametrize("key", ["api_key", "base_url"])
    def test_required_keys(self, key):
        cred = make_cloud_cred()
        del cred["provider"]["onecloud"][key]
        with pytest.raises(ValidationError, match=key):
            OnecloudConfig.from_sources(cred, {})

    @pytest.mark.parametrize(
        "url",
        [
            "http://onecloud.example.invalid/api",
            "https://user:pw@onecloud.example.invalid/api",
            "https://onecloud.example.invalid/api?x=1",
            "https://",
            "onecloud.example.invalid",
        ],
    )
    def test_base_url_must_be_plain_https(self, url):
        with pytest.raises(ValidationError, match="https"):
            OnecloudConfig.from_sources(make_cloud_cred(base_url=url), {})

    def test_api_key_format(self):
        with pytest.raises(ValidationError) as err:
            OnecloudConfig.from_sources(make_cloud_cred(api_key="bad key!"), {})
        assert "bad key" not in str(err.value)

    def test_bad_ssh_user(self):
        with pytest.raises(ValidationError, match="ssh_user"):
            OnecloudConfig.from_sources(make_cloud_cred(ssh_user="a b;"), {})
