"""Tests for cephforge.providers.factory."""

import pytest

from cephforge.core.exceptions import UnsupportedCloudError
from cephforge.providers.base import CloudProvider, SSHSettings
from cephforge.providers.factory import (
    _REGISTRY,
    get_provider,
    register_provider,
    registered_providers,
)
from cephforge.providers.ibmc import IbmcProvider
from cephforge.providers.ocpvirt import OcpVirtProvider
from cephforge.providers.onecloud import OnecloudProvider


class TestRegisteredProviders:
    def test_ibmc_registered(self):
        assert "ibmc" in registered_providers()

    def test_ocpvirt_registered(self):
        assert "ocpvirt" in registered_providers()

    def test_onecloud_registered(self):
        assert "onecloud" in registered_providers()

    def test_aws_not_registered(self):
        assert "aws" not in registered_providers()

    def test_sorted_order(self):
        providers = registered_providers()
        assert providers == sorted(providers)


class TestGetProvider:
    def test_ibmc_returns_ibmc_provider(self):
        p = get_provider("ibmc", credentials={"globals": {}})
        assert isinstance(p, IbmcProvider)

    def test_ocpvirt_returns_ocpvirt_provider(self):
        p = get_provider("ocpvirt", credentials={"globals": {}})
        assert isinstance(p, OcpVirtProvider)

    def test_onecloud_returns_onecloud_provider(self):
        p = get_provider("onecloud", credentials={"globals": {}})
        assert isinstance(p, OnecloudProvider)

    def test_unsupported_cloud_raises(self):
        with pytest.raises(UnsupportedCloudError):
            get_provider("openstack")

    def test_aws_raises_with_clear_message(self):
        with pytest.raises(UnsupportedCloudError, match="aws"):
            get_provider("aws")

    def test_aws_message_says_dropped(self):
        with pytest.raises(UnsupportedCloudError, match="dropped"):
            get_provider("aws")

    def test_error_message_lists_supported_clouds(self):
        with pytest.raises(UnsupportedCloudError) as exc_info:
            get_provider("unknown-cloud")
        msg = str(exc_info.value)
        assert "ibmc" in msg
        assert "ocpvirt" in msg
        assert "onecloud" in msg

    def test_credentials_forwarded(self):
        cred = {"globals": {"ibm-credentials": {"access-key": "k"}}}
        p = get_provider("ibmc", credentials=cred)
        assert p.cloud_cred == cred

    def test_custom_config_forwarded(self):
        cfg = {"ibmc_spawn_interval": "2.0"}
        p = get_provider("ibmc", custom_config=cfg)
        assert p.custom_config == cfg

    def test_none_credentials_becomes_empty_dict(self):
        p = get_provider("ibmc", credentials=None)
        assert p.cloud_cred == {}

    def test_none_custom_config_becomes_empty_dict(self):
        p = get_provider("ibmc", custom_config=None)
        assert p.custom_config == {}


class TestRegisterProvider:
    def test_register_new_provider(self):
        """Registering a new provider adds it to the registry."""

        class _TestCloud(CloudProvider):
            name = "test-factory-cloud-xyz"

            def __init__(self, cloud_cred=None, custom_config=None, **_kw):
                self.cloud_cred = cloud_cred or {}
                self.custom_config = custom_config or {}

            def validate_credentials(self):
                pass

            def create_nodes(self, cc, inv, run_id, inst, cc2):
                return {}

            def destroy_nodes(self, cc, inst, cc2, dry_run=False):
                return {}

            def ssh_settings(self, vm):
                return SSHSettings(username="u")

        try:
            register_provider(_TestCloud)
            assert "test-factory-cloud-xyz" in _REGISTRY
            p = get_provider("test-factory-cloud-xyz")
            assert isinstance(p, _TestCloud)
        finally:
            _REGISTRY.pop("test-factory-cloud-xyz", None)

    def test_register_non_provider_raises_type_error(self):
        with pytest.raises(TypeError):
            register_provider(object)  # type: ignore[arg-type]

    def test_register_provider_without_name_raises_value_error(self):
        class _NoName(CloudProvider):
            def __init__(self, cloud_cred=None, custom_config=None, **_kw):
                pass

            def validate_credentials(self):
                pass

            def create_nodes(self, cc, inv, run_id, inst, cc2):
                return {}

            def ssh_settings(self, vm):
                return SSHSettings(username="u")

        with pytest.raises(ValueError, match="name"):
            register_provider(_NoName)

    def test_register_returns_class_unchanged(self):
        """register_provider can be used as a decorator."""

        class _DecoCloud(CloudProvider):
            name = "test-deco-cloud-xyz"

            def __init__(self, cloud_cred=None, custom_config=None, **_kw):
                pass

            def validate_credentials(self):
                pass

            def create_nodes(self, cc, inv, run_id, inst, cc2):
                return {}

            def ssh_settings(self, vm):
                return SSHSettings(username="u")

        try:
            result = register_provider(_DecoCloud)
            assert result is _DecoCloud
        finally:
            _REGISTRY.pop("test-deco-cloud-xyz", None)
