"""Tests for cephforge.providers.ibmc.config."""

import random

import pytest
import yaml

from cephforge.core.exceptions import ValidationError
from cephforge.providers.ibmc.config import (
    IbmcConfig,
    IbmcCustomConfig,
    IbmcPlatform,
)
from tests.unit.ibmc_fakes import (
    PLACEHOLDER_IAM,
    make_cloud_cred,
    make_config,
    make_platform,
)


def first(items):
    return items[0]


def write_platform(tmp_path, name="vpc-a", **overrides):
    path = tmp_path / f"{name}.yaml"
    path.write_text(yaml.safe_dump(make_platform(**overrides)))
    return tmp_path


class TestCustomConfig:
    def test_defaults(self):
        custom = IbmcCustomConfig.from_mapping({})
        assert custom.vpc == ""
        assert custom.profile == ""
        assert custom.spawn_interval == 1.0
        assert custom.max_workers == 50

    def test_none_and_unrelated_keys(self):
        assert IbmcCustomConfig.from_mapping(None) == IbmcCustomConfig()
        assert IbmcCustomConfig.from_mapping({"use_ipv6": "true"}) == IbmcCustomConfig()

    def test_all_keys(self):
        custom = IbmcCustomConfig.from_mapping(
            {
                "ibmc_vpc": "vpc-a",
                "ibmc_profile": "bx2-8x32",
                "ibmc_spawn_interval": "0.5",
                "ibmc_max_workers": "7",
            }
        )
        assert custom == IbmcCustomConfig("vpc-a", "bx2-8x32", 0.5, 7)

    @pytest.mark.parametrize(
        "key,value",
        [
            ("ibmc_vpc", "../etc"),
            ("ibmc_vpc", "a/b"),
            ("ibmc_profile", "bx2 2x8"),
            ("ibmc_spawn_interval", "abc"),
            ("ibmc_spawn_interval", "-1"),
            ("ibmc_spawn_interval", "99999"),
            ("ibmc_max_workers", "0"),
            ("ibmc_max_workers", "x"),
            ("ibmc_max_workers", "100000"),
        ],
    )
    def test_invalid_values_rejected_without_echo(self, key, value):
        with pytest.raises(ValidationError) as exc_info:
            IbmcCustomConfig.from_mapping({key: value})
        assert value not in str(exc_info.value) or value in key


class TestPlatform:
    def test_load_and_fields(self, tmp_path):
        directory = write_platform(
            tmp_path,
            subnet_catalog={"test-1": {"ceph": ["r1", "r2"]}},
            zone_aliases={"zone-1": "test-1"},
            volume_profile="general-purpose",
        )
        platform = IbmcPlatform.load("vpc-a", directory)
        assert platform.vpc_name == "test-vpc"
        assert platform.datacenters == ["test-1", "test-2", "test-3"]
        assert platform.subnet_catalog == {"test-1": ["r1", "r2"]}
        assert platform.zone_aliases == {"zone-1": "test-1"}
        assert platform.volume_profile == "general-purpose"

    def test_missing_file(self, tmp_path):
        with pytest.raises(ValidationError, match="not found"):
            IbmcPlatform.load("nope", tmp_path)

    @pytest.mark.parametrize("name", ["../x", "a/b", "", ".hidden", "a b"])
    def test_invalid_name(self, tmp_path, name):
        with pytest.raises(ValidationError):
            IbmcPlatform.load(name, tmp_path)

    def test_empty_file(self, tmp_path):
        (tmp_path / "e.yaml").write_text("{}\n")
        with pytest.raises(ValidationError, match="empty"):
            IbmcPlatform.load("e", tmp_path)

    def test_http_service_url_rejected(self):
        with pytest.raises(ValidationError, match="https"):
            IbmcPlatform.from_mapping(
                make_platform(service_url="http://x.example.invalid")
            )

    def test_url_with_credentials_rejected(self):
        with pytest.raises(ValidationError, match="https"):
            IbmcPlatform.from_mapping(
                make_platform(service_url="https://user:pw@x.example.invalid/v1")
            )

    def test_bad_catalog(self):
        with pytest.raises(ValidationError):
            IbmcPlatform.from_mapping(make_platform(subnet_catalog=["x"]))
        with pytest.raises(ValidationError):
            IbmcPlatform.from_mapping(make_platform(subnet_catalog={"z": ["x"]}))

    def test_bad_names(self):
        with pytest.raises(ValidationError):
            IbmcPlatform.from_mapping(make_platform(security_group="a b"))
        with pytest.raises(ValidationError):
            IbmcPlatform.from_mapping(make_platform(datacenters=["ok", "bad/zone"]))
        with pytest.raises(ValidationError):
            IbmcPlatform.from_mapping(make_platform(networks=["x"]))

    def test_bad_fingerprint(self):
        with pytest.raises(ValidationError):
            IbmcPlatform.from_mapping(make_platform(ssh_key_fingerprints=["nope"]))


class TestFromSources:
    def build(self, cred=None, custom=None, conf_dir=None):
        return IbmcConfig.from_sources(
            cred or make_cloud_cred(), custom, conf_dir, choice_fn=first
        )

    def test_credentials_only(self):
        config = self.build()
        assert config.access_key == PLACEHOLDER_IAM
        assert config.service_url == "https://test.iaas.example.invalid/v1"
        assert config.vpc_name == "test-vpc"
        assert config.dns_zone_name == "test.example.invalid"
        assert config.zone == "test-1"
        assert config.available_datacenters == ["test-1"]
        assert config.private_key_path == "/keys/id_test"
        assert config.profile == ""
        assert config.volume_profile == "sdp"
        assert config.spawn_interval == 1.0
        assert config.max_workers == 50

    def test_platform_wins_over_credentials(self, tmp_path):
        directory = write_platform(
            tmp_path, vpc_name="platform-vpc", dns_zone_name="platform.example.invalid"
        )
        config = self.build(custom={"ibmc_vpc": "vpc-a"}, conf_dir=directory)
        assert config.vpc_name == "platform-vpc"
        assert config.dns_zone_name == "platform.example.invalid"
        assert config.available_datacenters == ["test-1", "test-2", "test-3"]
        assert config.profile == "bx2-2x8"
        assert config.profile_from_cli is False

    def test_cli_profile_wins(self, tmp_path):
        directory = write_platform(tmp_path)
        config = self.build(
            custom={"ibmc_vpc": "vpc-a", "ibmc_profile": "cx2-4x8"}, conf_dir=directory
        )
        assert config.profile == "cx2-4x8"
        assert config.profile_from_cli is True

    def test_datacenter_is_picked_from_platform(self, tmp_path):
        directory = write_platform(tmp_path)
        config = IbmcConfig.from_sources(
            make_cloud_cred(),
            {"ibmc_vpc": "vpc-a"},
            directory,
            choice_fn=lambda items: items[1],
        )
        assert config.zone == "test-2"

    def test_default_choice_is_random_member(self, tmp_path):
        directory = write_platform(tmp_path)
        random.seed(1)
        config = IbmcConfig.from_sources(
            make_cloud_cred(), {"ibmc_vpc": "vpc-a"}, directory
        )
        assert config.zone in ("test-1", "test-2", "test-3")

    def test_throttle_overrides(self):
        config = self.build(
            custom={"ibmc_spawn_interval": "0.25", "ibmc_max_workers": "9"}
        )
        assert config.spawn_interval == 0.25
        assert config.max_workers == 9

    def test_volume_profile_general_purpose_on_ci_vpc(self):
        config = self.build(make_cloud_cred(vpc_name="ci-vpc-01"))
        assert config.volume_profile == "general-purpose"

    def test_volume_profile_override(self):
        config = self.build(make_cloud_cred(volume_profile="custom"))
        assert config.volume_profile == "custom"

    def test_ssh_key_path_expanded(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HOME", str(tmp_path))
        config = self.build(make_cloud_cred(private_key_path="~/k"))
        assert config.private_key_path == str(tmp_path / "k")

    def test_ssh_key_path_optional(self):
        cred = make_cloud_cred()
        del cred["provider"]["ibmc"]["private_key_path"]
        assert self.build(cred).private_key_path == ""

    def test_fingerprints(self):
        fingerprint = "SHA256:" + "A" * 43
        config = self.build(make_cloud_cred(ssh_key_fingerprints=[fingerprint]))
        assert config.ssh_key_fingerprints == [fingerprint]

    @pytest.mark.parametrize("cred", [None, {}, {"provider": None}, {"provider": []}])
    def test_missing_provider(self, cred):
        with pytest.raises(ValidationError):
            IbmcConfig.from_sources(cred)

    def test_missing_section(self):
        with pytest.raises(ValidationError, match="provider.ibmc"):
            IbmcConfig.from_sources({"provider": {"other": {}}})

    def test_legacy_credentials_format_rejected(self):
        legacy = {
            "globals": {
                "ibm-credentials": {
                    "access-key": PLACEHOLDER_IAM,
                    "service-url": "https://test.iaas.example.invalid/v1",
                }
            }
        }
        with pytest.raises(ValidationError, match="provider"):
            IbmcConfig.from_sources(legacy)

    def test_legacy_access_key_name_rejected(self):
        cred = make_cloud_cred()
        section = cred["provider"]["ibmc"]
        section["access-key"] = section.pop("api_key")
        with pytest.raises(ValidationError, match="api_key") as exc_info:
            IbmcConfig.from_sources(cred)
        assert PLACEHOLDER_IAM not in str(exc_info.value)

    @pytest.mark.parametrize(
        "key",
        [
            "api_key",
            "service_url",
            "resource_group_id",
            "dns_svc_id",
            "zone_name",
            "vpc_name",
            "zone_id_model_name",
        ],
    )
    def test_each_required_key(self, key):
        cred = make_cloud_cred()
        del cred["provider"]["ibmc"][key]
        with pytest.raises(ValidationError, match=key):
            IbmcConfig.from_sources(cred)

    @pytest.mark.parametrize("value", ["", "short", "has space 0123456789", "a/b" * 10])
    def test_bad_api_key_not_echoed(self, value):
        with pytest.raises(ValidationError) as exc_info:
            IbmcConfig.from_sources(make_cloud_cred(api_key=value))
        assert "api_key" in str(exc_info.value)
        if value:
            assert value not in str(exc_info.value)

    def test_http_service_url(self):
        with pytest.raises(ValidationError, match="https"):
            IbmcConfig.from_sources(
                make_cloud_cred(service_url="http://x.example.invalid")
            )

    def test_bad_resource_group(self):
        with pytest.raises(ValidationError):
            IbmcConfig.from_sources(make_cloud_cred(resource_group_id="a b"))

    def test_repr_hides_access_key(self):
        config = self.build()
        assert PLACEHOLDER_IAM not in repr(config)
        assert PLACEHOLDER_IAM not in repr(make_config())


class TestDatacenterResolution:
    def platform_config(self, **platform):
        from cephforge.providers.ibmc.config import IbmcPlatform

        return make_config(
            platform=IbmcPlatform.from_mapping(make_platform(**platform))
        )

    def test_subnets_from_catalog_preferred(self):
        config = self.platform_config(
            subnet_catalog={"test-2": {"ceph": ["r1", "r2", "r3"]}}
        )
        assert config.datacenter_subnets("test-2") == ["r1", "r2", "r3"]

    def test_subnets_fall_back_to_networks(self):
        config = self.platform_config()
        assert config.datacenter_subnets("test-3") == ["sn-3"]

    def test_subnets_unknown_datacenter(self):
        assert self.platform_config().datacenter_subnets("elsewhere") == []

    def test_catalog_without_ceph_falls_back(self):
        config = self.platform_config(subnet_catalog={"test-1": {"cluster": ["x"]}})
        assert config.datacenter_subnets("test-1") == ["sn-1"]

    def test_resolve_datacenter_direct_and_alias(self):
        config = self.platform_config(zone_aliases={"zone-2": "test-2"})
        assert config.resolve_datacenter("test-3") == "test-3"
        assert config.resolve_datacenter("zone-2") == "test-2"

    def test_resolve_unknown_location(self):
        config = self.platform_config()
        with pytest.raises(ValidationError, match="zone-9"):
            config.resolve_datacenter("zone-9")

    def test_alias_to_foreign_datacenter(self):
        config = self.platform_config(zone_aliases={"zone-9": "other-1"})
        with pytest.raises(ValidationError):
            config.resolve_datacenter("zone-9")

    def test_default_subnet(self):
        assert self.platform_config().default_subnet == "sn-1"
        assert make_config(zone="nowhere").default_subnet == ""
