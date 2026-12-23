"""Tests for cephforge.providers.ocpvirt.config."""

import base64

import pytest
import yaml

from cephforge.core.exceptions import ValidationError
from cephforge.providers.ocpvirt.config import (
    OcpVirtConfig,
    OcpVirtCustomConfig,
    normalize_cpu,
    normalize_memory,
    normalize_secure_boot,
    resolve_image_name,
    validate_datasource_url,
)
from tests.unit.ocpvirt_fakes import CA_PEM, PLACEHOLDER_BEARER

NAMESPACE_CONF = {
    "server": "https://api.example.invalid:6443/",
    "namespace": "ns-runtime",
    "storage_class": "sc-one",
    "network": "net-1",
    "subnet": "192.0.2.0/24",
    "root_disk_size": "65Gi",
    "datasources": {"rhel9": "datasource://os-images/rhel9"},
}


def _cred(**section):
    body = {"token": PLACEHOLDER_BEARER}
    body.update(section)
    return {"provider": {"ocpvirt": body}}


@pytest.fixture
def conf_dir(tmp_path):
    directory = tmp_path / "ocpvirt"
    directory.mkdir()
    (directory / "ns-one.yaml").write_text(yaml.safe_dump(NAMESPACE_CONF))
    return directory


class TestCustomConfig:
    def test_defaults(self):
        cfg = OcpVirtCustomConfig.from_mapping({})
        assert cfg.profile == "o1.large"
        assert cfg.cpu is None and cfg.memory is None
        assert cfg.pvc_batch_size == 3
        assert cfg.vm_batch_size == 1
        assert cfg.secure_boot is True
        assert cfg.custom_sizing is False
        assert cfg.namespace_name is None

    def test_none_mapping(self):
        assert OcpVirtCustomConfig.from_mapping(None).profile == "o1.large"

    def test_custom_sizing(self):
        cfg = OcpVirtCustomConfig.from_mapping(
            {"ocpvirt_cpu": "4", "ocpvirt_memory": "16Gi"}
        )
        assert (cfg.cpu, cfg.memory, cfg.profile) == (4, "16Gi", None)
        assert cfg.custom_sizing is True

    def test_hyphen_aliases(self):
        cfg = OcpVirtCustomConfig.from_mapping(
            {
                "ocpvirt-cpu": "2",
                "ocpvirt-memory": "8",
                "ocpvirt-secure-boot": "false",
            }
        )
        assert cfg.cpu == 2
        assert cfg.memory == "8Gi"
        assert cfg.secure_boot is False

    def test_profile(self):
        cfg = OcpVirtCustomConfig.from_mapping({"ocpvirt_profile": "u1.xlarge"})
        assert cfg.profile == "u1.xlarge"

    def test_only_cpu_rejected(self):
        with pytest.raises(ValidationError, match="both be set"):
            OcpVirtCustomConfig.from_mapping({"ocpvirt_cpu": "4"})

    def test_only_memory_rejected(self):
        with pytest.raises(ValidationError, match="both be set"):
            OcpVirtCustomConfig.from_mapping({"ocpvirt_memory": "4Gi"})

    def test_profile_with_cpu_memory_rejected(self):
        with pytest.raises(ValidationError, match="mutually exclusive"):
            OcpVirtCustomConfig.from_mapping(
                {
                    "ocpvirt_profile": "o1.large",
                    "ocpvirt_cpu": "4",
                    "ocpvirt_memory": "16Gi",
                }
            )

    def test_batch_sizes(self):
        cfg = OcpVirtCustomConfig.from_mapping(
            {"pvc_batch_size": "7", "vm_batch_size": "2"}
        )
        assert (cfg.pvc_batch_size, cfg.vm_batch_size) == (7, 2)

    @pytest.mark.parametrize("raw", ["abc", "0", "-3", ""])
    def test_invalid_batch_size_falls_back(self, raw):
        cfg = OcpVirtCustomConfig.from_mapping({"pvc_batch_size": raw})
        assert cfg.pvc_batch_size >= 1

    def test_zero_batch_size_clamped(self):
        assert (
            OcpVirtCustomConfig.from_mapping({"vm_batch_size": "0"}).vm_batch_size == 1
        )

    @pytest.mark.parametrize("name", ["../x", "a/b", "a b", "-lead", ""])
    def test_bad_namespace_name(self, name):
        if name == "":
            assert OcpVirtCustomConfig.from_mapping({"ocpvirt_namespace": name})
            return
        with pytest.raises(ValidationError, match="ocpvirt_namespace"):
            OcpVirtCustomConfig.from_mapping({"ocpvirt_namespace": name})

    def test_bad_profile_name(self):
        with pytest.raises(ValidationError, match="ocpvirt_profile"):
            OcpVirtCustomConfig.from_mapping({"ocpvirt_profile": "a b;rm"})


class TestNormalizers:
    @pytest.mark.parametrize("value, expected", [("4", 4), (2, 2), (" 8 ", 8)])
    def test_cpu(self, value, expected):
        assert normalize_cpu(value) == expected

    @pytest.mark.parametrize("value", ["0", "-1", "x", "1.5", None])
    def test_cpu_invalid(self, value):
        with pytest.raises(ValidationError, match="ocpvirt_cpu"):
            normalize_cpu(value)

    @pytest.mark.parametrize(
        "value, expected",
        [("16Gi", "16Gi"), ("16", "16Gi"), ("8192Mi", "8192Mi"), ("2T", "2T")],
    )
    def test_memory(self, value, expected):
        assert normalize_memory(value) == expected

    @pytest.mark.parametrize("value", ["", "abc", "0", "-4Gi", "1.5Gi", None, "4Pi"])
    def test_memory_invalid(self, value):
        with pytest.raises(ValidationError, match="ocpvirt_memory"):
            normalize_memory(value)

    @pytest.mark.parametrize(
        "value, expected",
        [
            (None, True),
            ("", True),
            ("true", True),
            ("YES", True),
            ("0", False),
            ("off", False),
            (False, False),
        ],
    )
    def test_secure_boot(self, value, expected):
        assert normalize_secure_boot(value) is expected

    def test_secure_boot_invalid(self):
        with pytest.raises(ValidationError, match="ocpvirt_secure_boot"):
            normalize_secure_boot("maybe")


class TestDatasource:
    def test_valid(self):
        url = "datasource://os-images/rhel9"
        assert validate_datasource_url(url, "x") == url

    @pytest.mark.parametrize(
        "url",
        [
            "http://x/y",
            "datasource://onlyone",
            "datasource://a/b/c",
            "datasource:///b",
            "datasource://A_B/name",
            "datasource://ns/na me",
        ],
    )
    def test_invalid(self, url):
        with pytest.raises(ValidationError):
            validate_datasource_url(url, "image-name")

    def test_short_name_resolved(self):
        out = resolve_image_name(
            "datasource://rhel9", {"rhel9": "datasource://os-images/rhel9"}
        )
        assert out == "datasource://os-images/rhel9"

    def test_full_url_passthrough(self):
        assert resolve_image_name("datasource://ns/img", {}) == "datasource://ns/img"

    def test_unknown_short_name(self):
        with pytest.raises(ValidationError, match="datasources"):
            resolve_image_name("datasource://nope", {"rhel9": "datasource://a/b"})

    def test_non_datasource_unchanged(self):
        assert resolve_image_name(" https://h/i.qcow2 ", {}) == "https://h/i.qcow2"
        assert resolve_image_name("quay.io/x/y:1", None) == "quay.io/x/y:1"

    def test_bad_datasource_mapping_entry(self):
        with pytest.raises(ValidationError):
            resolve_image_name("datasource://a", {"a": "http://evil/x"})

    def test_datasources_not_mapping(self):
        with pytest.raises(ValidationError, match="mapping"):
            resolve_image_name("datasource://a", ["x"])


class TestFromSources:
    def test_merge(self, conf_dir):
        cfg = OcpVirtConfig.from_sources(
            _cred(private_key_path="~/k"), "ns-one", conf_dir
        )
        assert cfg.server == "https://api.example.invalid:6443"
        assert cfg.namespace == "ns-runtime"
        assert cfg.storage_class == "sc-one"
        assert cfg.network == "net-1"
        assert cfg.subnet == "192.0.2.0/24"
        assert cfg.root_disk_size == "65Gi"
        assert cfg.access_modes == ["ReadWriteOnce"]
        assert cfg.token == PLACEHOLDER_BEARER
        assert cfg.private_key_path.endswith("/k") and "~" not in cfg.private_key_path

    def test_credentials_override_namespace_config(self, conf_dir):
        cfg = OcpVirtConfig.from_sources(
            _cred(network="other-net", storage_class="sc-two"), "ns-one", conf_dir
        )
        assert cfg.network == "other-net"
        assert cfg.storage_class == "sc-two"

    def test_ca_data_decoded(self, conf_dir):
        encoded = base64.b64encode(CA_PEM.encode()).decode()
        cfg = OcpVirtConfig.from_sources(
            _cred(certificate_authority_data=encoded), "ns-one", conf_dir
        )
        assert cfg.ca_cert_data == CA_PEM

    def test_ssl_ca_cert_path(self, conf_dir, tmp_path):
        ca = tmp_path / "ca.crt"
        ca.write_text(CA_PEM)
        cfg = OcpVirtConfig.from_sources(_cred(ssl_ca_cert=str(ca)), "ns-one", conf_dir)
        assert cfg.ssl_ca_cert == str(ca)

    def test_ssl_ca_cert_missing_file(self, conf_dir, tmp_path):
        with pytest.raises(ValidationError, match="ssl_ca_cert"):
            OcpVirtConfig.from_sources(
                _cred(ssl_ca_cert=str(tmp_path / "nope.crt")), "ns-one", conf_dir
            )

    @pytest.mark.parametrize("cert", ["!!!notbase64", "aGVsbG8="])
    def test_bad_ca_data(self, conf_dir, cert):
        with pytest.raises(ValidationError, match="certificate_authority_data"):
            OcpVirtConfig.from_sources(
                _cred(certificate_authority_data=cert), "ns-one", conf_dir
            )

    def test_repr_hides_secrets(self, conf_dir):
        encoded = base64.b64encode(CA_PEM.encode()).decode()
        cfg = OcpVirtConfig.from_sources(
            _cred(certificate_authority_data=encoded), "ns-one", conf_dir
        )
        text = repr(cfg)
        assert PLACEHOLDER_BEARER not in text
        assert "MIIFAKE" not in text

    @pytest.mark.parametrize(
        "cred",
        [
            None,
            {},
            {"provider": None},
            {"provider": {}},
            {"provider": {"ocpvirt": None}},
            {"provider": {"ocpvirt": {"server": "x"}}},
        ],
    )
    def test_missing_credential_sections(self, conf_dir, cred):
        with pytest.raises(ValidationError):
            OcpVirtConfig.from_sources(cred, "ns-one", conf_dir)

    def test_legacy_credentials_format_rejected(self, conf_dir):
        legacy = {"globals": {"ocpvirt-credentials": {"token": PLACEHOLDER_BEARER}}}
        with pytest.raises(ValidationError, match="provider"):
            OcpVirtConfig.from_sources(legacy, "ns-one", conf_dir)

    def test_namespace_required(self, conf_dir):
        with pytest.raises(ValidationError, match="ocpvirt_namespace is required"):
            OcpVirtConfig.from_sources(_cred(), None, conf_dir)

    def test_namespace_file_missing(self, conf_dir):
        with pytest.raises(ValidationError, match="not found"):
            OcpVirtConfig.from_sources(_cred(), "absent", conf_dir)

    @pytest.mark.parametrize("name", ["../ns-one", "a/../ns-one", "/etc/passwd"])
    def test_namespace_traversal_rejected(self, conf_dir, name):
        with pytest.raises(ValidationError, match="ocpvirt_namespace may only"):
            OcpVirtConfig.from_sources(_cred(), name, conf_dir)

    def test_empty_namespace_file(self, conf_dir):
        (conf_dir / "empty.yaml").write_text("")
        with pytest.raises(ValidationError, match="empty"):
            OcpVirtConfig.from_sources(_cred(), "empty", conf_dir)

    def test_invalid_yaml_message_has_no_content(self, conf_dir):
        (conf_dir / "bad.yaml").write_text("server: [unclosed SECRETVALUE")
        with pytest.raises(ValidationError) as info:
            OcpVirtConfig.from_sources(_cred(), "bad", conf_dir)
        assert "SECRETVALUE" not in str(info.value)

    def test_unix_symlink_escape_rejected(self, conf_dir, tmp_path):
        outside = tmp_path / "outside.yaml"
        outside.write_text(yaml.safe_dump(NAMESPACE_CONF))
        (conf_dir / "link.yaml").symlink_to(outside)
        with pytest.raises(ValidationError, match="not found"):
            OcpVirtConfig.from_sources(_cred(), "link", conf_dir)


class TestFromMapping:
    def _merged(self, **changes):
        merged = dict(NAMESPACE_CONF)
        merged["token"] = PLACEHOLDER_BEARER
        merged.update(changes)
        return merged

    @pytest.mark.parametrize("key", ["namespace", "server", "storage_class"])
    def test_required_namespace_keys(self, key):
        merged = self._merged()
        del merged[key]
        with pytest.raises(ValidationError, match=key):
            OcpVirtConfig.from_mapping(merged)

    def test_token_required(self):
        merged = self._merged()
        del merged["token"]
        with pytest.raises(ValidationError, match="token"):
            OcpVirtConfig.from_mapping(merged)

    @pytest.mark.parametrize("token", ["has space", "new\nline", "a" * 9000])
    def test_token_format(self, token):
        with pytest.raises(ValidationError) as info:
            OcpVirtConfig.from_mapping(self._merged(token=token))
        assert token.strip() not in str(info.value)

    @pytest.mark.parametrize(
        "server",
        [
            "http://api.example.invalid:6443",
            "ftp://x",
            "api.example.invalid",
            "https://user:pw@api.example.invalid",
            "https://",
        ],
    )
    def test_server_must_be_https(self, server):
        with pytest.raises(ValidationError, match="https"):
            OcpVirtConfig.from_mapping(self._merged(server=server))

    def test_bad_datasource_entry(self):
        with pytest.raises(ValidationError, match="datasources.bad"):
            OcpVirtConfig.from_mapping(self._merged(datasources={"bad": "https://x/y"}))

    def test_datasources_must_be_mapping(self):
        with pytest.raises(ValidationError, match="datasources"):
            OcpVirtConfig.from_mapping(self._merged(datasources=["a"]))

    @pytest.mark.parametrize("size", ["abc", "0Gi", "-5Gi", "10 Gi"])
    def test_root_disk_size(self, size):
        with pytest.raises(ValidationError, match="root_disk_size"):
            OcpVirtConfig.from_mapping(self._merged(root_disk_size=size))

    def test_root_disk_default(self):
        merged = self._merged()
        del merged["root_disk_size"]
        assert OcpVirtConfig.from_mapping(merged).root_disk_size == "80Gi"

    @pytest.mark.parametrize("modes", ["Bogus", ["ReadWriteOnce", "x"], 5])
    def test_access_modes_invalid(self, modes):
        with pytest.raises(ValidationError, match="access_modes"):
            OcpVirtConfig.from_mapping(self._merged(access_modes=modes))

    def test_access_modes_string(self):
        cfg = OcpVirtConfig.from_mapping(self._merged(access_modes="ReadWriteMany"))
        assert cfg.access_modes == ["ReadWriteMany"]

    def test_bad_subnet(self):
        with pytest.raises(ValidationError, match="subnet"):
            OcpVirtConfig.from_mapping(self._merged(subnet="not-a-cidr"))

    def test_network_default(self):
        merged = self._merged()
        del merged["network"]
        assert OcpVirtConfig.from_mapping(merged).network == "default"

    def test_bad_network(self):
        with pytest.raises(ValidationError, match="network"):
            OcpVirtConfig.from_mapping(self._merged(network="a b; x"))

    def test_bad_namespace_value(self):
        with pytest.raises(ValidationError, match="namespace"):
            OcpVirtConfig.from_mapping(self._merged(namespace="Bad_NS"))

    def test_resolve_image(self):
        cfg = OcpVirtConfig.from_mapping(self._merged())
        assert cfg.resolve_image("datasource://rhel9") == "datasource://os-images/rhel9"
