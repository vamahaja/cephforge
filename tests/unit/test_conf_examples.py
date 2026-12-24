"""The files under conf/ and docs/ validate; the examples hold no real secrets."""

import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

from cephforge import cli
from cephforge.cli.provision import up
from cephforge.core import config
from cephforge.core import logger as log
from cephforge.manifest import config as manifest_config
from cephforge.providers.factory import get_provider
from cephforge.providers.ibmc import plan as ibmc_plan
from cephforge.providers.ibmc.config import IbmcConfig, IbmcPlatform
from cephforge.providers.ocpvirt import sizing as ocpvirt_sizing
from cephforge.providers.ocpvirt.config import OcpVirtConfig
from cephforge.providers.ocpvirt.provider import OcpVirtProvider
from cephforge.providers.onecloud import plan as onecloud_plan
from cephforge.providers.onecloud.config import OnecloudConfig

ROOT = Path(__file__).resolve().parents[2]
CONF = ROOT / "conf"
DOCS = ROOT / "docs"
OS_CONF_DIR = CONF / "os"
TOPOLOGIES_DIR = ROOT / "topologies"
PROVIDERS_DIR = CONF / "providers"
TOPOLOGY = TOPOLOGIES_DIR / "minimal" / "4node-3mon-2osd-1client.yaml"
MANIFEST_CONFIG = DOCS / "manifest" / "config-example.yaml"
OCPVIRT_CRED = DOCS / "ocpvirt" / "cred-example.yaml"
IBMC_CRED = DOCS / "ibmc" / "cred-example.yaml"
ONECLOUD_CRED = DOCS / "onecloud" / "cred-example.yaml"
OCPVIRT_NAMESPACE_DIR = PROVIDERS_DIR / "ocpvirt"
NAMESPACES = sorted(OCPVIRT_NAMESPACE_DIR.glob("*.yaml"))
IBMC_VPC_DIR = PROVIDERS_DIR / "ibmc"
VPCS = sorted(IBMC_VPC_DIR.glob("*.yaml"))
# Credential examples under docs/: placeholders only. conf/ holds the real
# test configurations, which are validated instead.
EXAMPLE_FILES = sorted(DOCS.rglob("*.yaml"))
OS_CONFS = {
    "ibmc": ["rhel-9-latest.yaml", "rhel-10-latest.yaml"],
    "ocpvirt": ["rhel-9-latest.yaml", "rhel-10-latest.yaml"],
    "onecloud": [
        "rhel-9.8-server-x86_64-medium.yaml",
        "rhel-10.2-server-x86_64-medium.yaml",
    ],
}
CASES = [(provider, name) for provider, names in OS_CONFS.items() for name in names]


def load(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(("cloud", "name"), CASES)
def test_vm_conf_passes_validate_vm_conf(cloud, name):
    config.validate_vm_conf(load(OS_CONF_DIR / cloud / name), cloud)


@pytest.mark.parametrize("cloud", sorted(OS_CONFS))
def test_every_vm_conf_file_is_listed(cloud):
    files = sorted(p.name for p in (OS_CONF_DIR / cloud).glob("*.yaml"))
    assert files == sorted(OS_CONFS[cloud])


def rel(path):
    return str(path.relative_to(ROOT))


def ceph_cluster():
    return load(TOPOLOGY)["spec"]["ceph-cluster"][0]


def test_example_files_are_found():
    names = {rel(path) for path in EXAMPLE_FILES}
    assert "docs/ocpvirt/cred-example.yaml" in names
    assert "docs/ibmc/cred-example.yaml" in names
    assert "docs/manifest/config-example.yaml" in names
    assert "docs/onecloud/cred-example.yaml" in names


def namespace_id(path):
    return path.stem


@pytest.mark.parametrize("path", EXAMPLE_FILES, ids=rel)
def test_yaml_parses_to_a_mapping(path):
    assert isinstance(load(path), dict)


@pytest.mark.parametrize("path", NAMESPACES, ids=namespace_id)
class TestOcpVirtNamespaces:
    def test_vm_conf_is_accepted(self, path):
        cfg = OcpVirtConfig.from_sources(
            load(OCPVIRT_CRED), path.stem, OCPVIRT_NAMESPACE_DIR
        )
        params = ocpvirt_sizing.validate_vm_conf(
            load(OS_CONF_DIR / "ocpvirt" / "rhel-9-latest.yaml"), ceph_cluster(), cfg
        )
        # The short name is resolved through the namespace config.
        assert params.image_name.startswith("datasource://")
        assert params.image_name != "datasource://rhel9"
        assert params.cloud_data.startswith("#cloud-config")
        assert len(ocpvirt_sizing.node_entries(ceph_cluster())) == 4

    def test_passes_validate_credentials(self, path):
        OcpVirtProvider(
            cloud_cred=load(OCPVIRT_CRED),
            custom_config={"ocpvirt_namespace": path.stem},
            conf_dir=OCPVIRT_NAMESPACE_DIR,
        ).validate_credentials()

    def test_cli_accepts_the_namespace(self, path, tmp_path):
        argv = [
            "provision",
            "up",
            "--topology",
            str(TOPOLOGY),
            "--output-cluster-conf",
            str(tmp_path / "cluster-conf.yaml"),
            "--os-conf",
            str(OS_CONF_DIR / "ocpvirt" / "rhel-9-latest.yaml"),
            "--provider",
            "ocpvirt",
            "--env",
            "example",
            "--credentials",
            str(OCPVIRT_CRED),
            "-c",
            f"ocpvirt_namespace={path.stem}",
        ]
        inputs = up.validate_inputs(cli.build_parser().parse_args(argv))
        prepared = config.prepare_run(inputs, tmp_path)
        log.close_handlers()
        assert len(prepared.topology["spec"]["ceph-cluster"]) == 1
        assert prepared.os_conf["instance"]["create"]


@pytest.mark.parametrize("path", VPCS, ids=lambda path: path.stem)
class TestIbmcVpcs:
    def test_platform_is_valid(self, path):
        platform = IbmcPlatform.load(path.stem, IBMC_VPC_DIR)
        assert platform.vpc_name == path.stem
        assert platform.datacenters
        assert set(platform.networks) <= set(platform.datacenters)
        assert platform.private_key and platform.security_group and platform.profile

    def test_vm_conf_is_accepted(self, path):
        cfg = IbmcConfig.from_sources(
            load(IBMC_CRED),
            {"ibmc_vpc": path.stem},
            IBMC_VPC_DIR,
            choice_fn=lambda zones: zones[0],
        )
        cluster = ceph_cluster()
        params = ibmc_plan.validate_vm_conf(
            load(OS_CONF_DIR / "ibmc" / "rhel-9-latest.yaml"), cluster, cfg
        )
        specs = ibmc_plan.build_specs(cluster, params, cfg, "ABC123", "example")
        assert len(specs) == 4
        assert {spec.zone for spec in specs} == {cfg.zone}
        assert all(spec.subnet_name for spec in specs)

    def test_passes_validate_credentials(self, path):
        get_provider(
            "ibmc",
            load(IBMC_CRED),
            {"ibmc_vpc": path.stem},
            conf_dir=IBMC_VPC_DIR,
        ).validate_credentials()


@pytest.mark.parametrize("name", OS_CONFS["onecloud"])
class TestOnecloudOsConfs:
    def test_deployment_is_valid(self, name):
        cfg = OnecloudConfig.from_sources(load(ONECLOUD_CRED), {})
        deployment = onecloud_plan.validate_vm_conf(
            load(OS_CONF_DIR / "onecloud" / name), cfg
        )
        assert deployment.image_id and deployment.project_id
        assert deployment.resources == "medium"

    def test_specs_match_the_cluster(self, name):
        specs = onecloud_plan.build_specs(ceph_cluster(), "ABC123", "example")
        assert [spec.node_key for spec in specs] == [
            "node1",
            "node2",
            "node3",
            "node4",
        ]
        assert [len(spec.disk_sizes) for spec in specs] == [0, 3, 3, 0]
        assert all(len(spec.vm_name) <= onecloud_plan.VM_NAME_MAX for spec in specs)

    def test_passes_validate_credentials(self, name):
        get_provider("onecloud", load(ONECLOUD_CRED), {}).validate_credentials()


def test_ibmc_vpcs_are_found():
    assert {p.stem for p in VPCS} == {
        "ci-vpc-01",
        "vpc-block",
        "vpc-cephci",
        "vpc-cephfs",
        "vpc-dmfg",
        "vpc-nfsg",
        "vpc-rgw",
        "vpc-scale-tokyo",
    }


def test_ibmc_credentials_work_without_a_platform_file():
    get_provider(
        "ibmc", load(IBMC_CRED), {}, conf_dir=IBMC_VPC_DIR
    ).validate_credentials()


def test_ibmc_vm_conf_is_accepted():
    cfg = IbmcConfig.from_sources(
        load(IBMC_CRED),
        {"ibmc_vpc": "vpc-cephci"},
        IBMC_VPC_DIR,
        choice_fn=lambda zones: zones[0],
    )
    cluster = ceph_cluster()
    params = ibmc_plan.validate_vm_conf(
        load(OS_CONF_DIR / "ibmc" / "rhel-9-latest.yaml"), cluster, cfg
    )
    specs = ibmc_plan.build_specs(cluster, params, cfg, "ABC123", "example")
    assert [spec.node_key for spec in specs] == [
        "node1",
        "node2",
        "node3",
        "node4",
    ]
    assert [spec.no_of_volumes for spec in specs] == [0, 3, 3, 0]
    assert {spec.disk_size for spec in specs if spec.no_of_volumes} == {20}
    assert all(spec.cloud_data.startswith("#cloud-config") for spec in specs)


def test_namespaces_are_found():
    assert {p.stem for p in NAMESPACES} == {
        "rdu3_ceph_ci",
        "rdu3_ceph_core",
        "rdu3_ceph_jenkins",
        "rdu3_ceph_perf",
        "rdu3_ceph_sys_test",
        "rdu3_ceph_teuthology",
    }


def test_manifest_config_example_is_valid(monkeypatch):
    monkeypatch.setenv("QE_CEPH_MANIFEST_TOKEN", "placeholder")
    cfg = manifest_config.load_config(MANIFEST_CONFIG)
    assert cfg.url.startswith("https://") and cfg.ref == "main"
    assert cfg.token == "placeholder"
    assert set(cfg.releases) == {"community", "redhat", "ibm"}


def test_manifest_config_example_never_holds_a_token():
    data = load(MANIFEST_CONFIG)["manifest"]
    assert "token" not in data
    assert data["token_env"].isupper()


@pytest.mark.parametrize(
    ("path", "provider"),
    [(OCPVIRT_CRED, "ocpvirt"), (IBMC_CRED, "ibmc"), (ONECLOUD_CRED, "onecloud")],
    ids=["ocpvirt", "ibmc", "onecloud"],
)
def test_credential_examples_use_the_unified_schema(path, provider):
    data = load(path)
    assert set(data["provider"]) == {provider}
    assert "globals" not in data
    assert "cdn_credentials" not in data


def test_ibmc_example_uses_api_key():
    section = load(IBMC_CRED)["provider"]["ibmc"]
    assert "api_key" in section
    assert "access-key" not in section


def test_credential_examples_merge_into_one_configuration(tmp_path):
    """Overlaying the examples on each other keeps every provider section."""
    merged = config.deep_merge(
        config.deep_merge(load(OCPVIRT_CRED), load(IBMC_CRED)), load(ONECLOUD_CRED)
    )
    assert set(merged["provider"]) == {"ocpvirt", "ibmc", "onecloud"}
    OcpVirtConfig.from_sources(merged, NAMESPACES[0].stem, OCPVIRT_NAMESPACE_DIR)
    IbmcConfig.from_sources(merged, {}, IBMC_VPC_DIR)
    OnecloudConfig.from_sources(merged, {})


def test_cli_accepts_an_example_as_config_without_credentials(tmp_path):
    argv = [
        "provision",
        "up",
        "--topology",
        str(TOPOLOGY),
        "--output-cluster-conf",
        str(tmp_path / "cluster-conf.yaml"),
        "--os-conf",
        str(OS_CONF_DIR / "ibmc" / "rhel-9-latest.yaml"),
        "--provider",
        "ibmc",
        "--env",
        "example",
        "--config",
        str(IBMC_CRED),
    ]
    inputs = up.validate_inputs(cli.build_parser().parse_args(argv))
    assert inputs.config == IBMC_CRED
    assert inputs.credentials is None


def test_credential_example_needs_real_values():
    # The values are fake on purpose: the file says so for its users.
    assert "replace" in OCPVIRT_CRED.read_text(encoding="utf-8").lower()
    assert "replace" in IBMC_CRED.read_text(encoding="utf-8").lower()
    assert "replace" in ONECLOUD_CRED.read_text(encoding="utf-8").lower()


# Nothing in docs/ may look like a real secret or a real host.
PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*")
LONG_BASE64_RE = re.compile(r"[A-Za-z0-9+/]{40,}={0,2}")
SSH_KEY_RE = re.compile(r"\b(ssh-(rsa|ed25519|dss)|ecdsa-sha2-\S+)\s+AAAA\S{20,}")
URL_RE = re.compile(r"https?://[^\s\"'<>]+")
INTERNAL_HOST_RE = re.compile(r"(ibm\.com|redhat\.com|\.ceph\.|magna\d+)", re.I)


@pytest.mark.parametrize("path", EXAMPLE_FILES, ids=rel)
class TestNoSecrets:
    def test_no_private_key(self, path):
        assert not PRIVATE_KEY_RE.search(path.read_text(encoding="utf-8"))

    def test_no_jwt_or_long_base64(self, path):
        text = path.read_text(encoding="utf-8")
        assert not JWT_RE.search(text)
        assert not LONG_BASE64_RE.search(text)

    def test_no_public_key_material(self, path):
        assert not SSH_KEY_RE.search(path.read_text(encoding="utf-8"))

    def test_no_internal_hosts(self, path):
        assert not INTERNAL_HOST_RE.search(path.read_text(encoding="utf-8"))

    def test_urls_use_reserved_or_placeholder_hosts(self, path):
        for url in URL_RE.findall(path.read_text(encoding="utf-8")):
            host = urlsplit(url).hostname or ""
            assert host.endswith(".invalid") or host == "example.com", url


def test_secret_heuristics_detect_samples():
    assert PRIVATE_KEY_RE.search("-----BEGIN OPENSSH PRIVATE KEY-----")
    assert JWT_RE.search("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3.c2lnbmF0dXJl")
    assert LONG_BASE64_RE.search("A" * 40)
    assert SSH_KEY_RE.search("ssh-rsa AAAAB3NzaC1yc2EAAAAexampleexampleexample")
    assert INTERNAL_HOST_RE.search("http://x.redhat.com")
