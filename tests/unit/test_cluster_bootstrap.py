"""Tests for cephforge.cluster.bootstrap (commands run on fake nodes)."""

import pytest

from cephforge.cluster import bootstrap as bs
from cephforge.cluster.build import ResolvedBuild
from cephforge.cluster.options import BootstrapOptions, CephSetting
from cephforge.core.exceptions import NodeError, ValidationError
from tests.unit.cluster_fakes import FakeExec, make_cluster

IMAGE = "registry.invalid/ceph/ceph:1"
PUBKEY = "ssh-rsa AAAAB3NzaC1yc2E= ceph-FSID"
SECRET = "s3cr3t-pass'word"


def build(**kw):
    values = dict(
        flavor="redhat",
        release="9.1",
        ceph_repo_url="https://repo.invalid/ceph",
        ceph_base_image=IMAGE,
    )
    values.update(kw)
    return ResolvedBuild(**values)


def options(cluster, **kw):
    installer = cluster.get_node_by_id("node1")
    return BootstrapOptions(installer=installer, mon_ip_node=installer, **kw)


@pytest.fixture
def ex(monkeypatch):
    fake = FakeExec().install(monkeypatch)

    def reads(node, cmd):
        files = {
            "cat /etc/ceph/ceph.pub": PUBKEY + "\n",
            "cat /etc/ceph/ceph.conf": "[global]\nfsid = x\n",
            "cat /etc/ceph/ceph.client.admin.keyring": "[client.admin]\nkey = k\n",
        }
        if cmd in files:
            return files[cmd], "", 0
        return None

    fake.handlers.append(reads)
    return fake


class TestHelpers:
    @pytest.mark.parametrize(
        "release, expected",
        [("9.1", True), ("9.2", True), ("10.0", True), ("9.0", False), (None, False)]
        + [("squid", False), ("", False)],
    )
    def test_release_at_least(self, release, expected):
        assert bs.release_at_least(release, (9, 1)) is expected

    @pytest.mark.parametrize(
        "image, host",
        [
            ("registry.invalid/ceph/ceph:1", "registry.invalid"),
            ("registry.invalid:5000/ceph:1", "registry.invalid:5000"),
            ("localhost/ceph:1", "localhost"),
            ("ceph/ceph:1", None),
            ("ceph:1", None),
        ],
    )
    def test_registry_host(self, image, host):
        assert bs.registry_host(image) == host

    def test_registry_credentials(self):
        config = {"registries": {"r.invalid": {"username": "u", "password": "p"}}}
        assert bs.registry_credentials(config, "r.invalid") == ("u", "p")
        assert bs.registry_credentials(config, "other") is None
        assert bs.registry_credentials({}, "r.invalid") is None
        assert (
            bs.registry_credentials({"registries": {"r.invalid": {}}}, "r.invalid")
            is None
        )

    def test_login_command_reads_the_password_from_stdin(self):
        cmd = bs.build_registry_login_command("r.invalid", "user", SECRET)
        assert "--password-stdin" in cmd and "--password " not in cmd
        assert cmd.startswith("printf %s ")

    def test_render_ini(self):
        text = bs.render_ini({"global": {"a": "1"}, "mon": {"b": "x y"}})
        assert text == "[global]\na = 1\n\n[mon]\nb = x y\n"

    def test_public_networks_are_unique_and_ordered(self):
        cluster = make_cluster()
        subnets = ["10.0.1.0/24", "10.0.2.0/24", "10.0.1.0/24"]
        for node, subnet in zip(cluster, subnets, strict=True):
            node.ipv4_subnet = subnet
        assert bs.public_networks(cluster) == ["10.0.1.0/24", "10.0.2.0/24"]


class TestBootstrapCommand:
    def cmd(self, opts_kw=None, **build_kw):
        cluster = make_cluster()
        return bs.build_bootstrap_command(
            options(cluster, **(opts_kw or {})), build(**build_kw), "10.0.0.1"
        )

    def test_minimal(self):
        assert self.cmd() == (f"cephadm --image {IMAGE} bootstrap --mon-ip 10.0.0.1")

    def test_image_is_a_global_option_before_bootstrap(self):
        cmd = self.cmd()
        assert cmd.index("--image") < cmd.index("bootstrap")

    def test_all_options(self):
        cmd = self.cmd(
            dict(
                fsid="abc",
                skip_dashboard=True,
                skip_monitoring_stack=True,
                orphan_initial_daemons=True,
                ssl_dashboard_port=8444,
                initial_dashboard_user="qe",
                initial_dashboard_password=SECRET,
                cluster_network="10.9.0.0/16",
            )
        )
        for part in (
            "--fsid abc",
            "--skip-dashboard",
            "--skip-monitoring-stack",
            "--orphan-initial-daemons",
            "--ssl-dashboard-port 8444",
            "--initial-dashboard-user qe",
            "--cluster-network 10.9.0.0/16",
        ):
            assert part in cmd
        assert "--initial-dashboard-password 's3cr3t-pass'\"'\"'word'" in cmd

    def test_config_file(self):
        cluster = make_cluster()
        cmd = bs.build_bootstrap_command(
            options(cluster), build(), "10.0.0.1", "/root/x.conf"
        )
        assert cmd.endswith("--config /root/x.conf")

    @pytest.mark.parametrize(
        "flavor, release, accepted",
        [
            ("ibm", "9.1", True),
            ("ibm", "9.0", False),
            ("redhat", "9.1", False),
            ("community", None, False),
        ],
    )
    def test_license_acceptance(self, flavor, release, accepted):
        cmd = self.cmd(flavor=flavor, release=release)
        assert ("--automatically-accept-license" in cmd) is accepted


class TestSteps:
    def test_repo_on_all_nodes_and_cephadm_on_the_installer(self, ex):
        cluster = make_cluster()
        bs.setup_repo_and_cephadm(cluster, cluster.get_node_by_id("node1"), build())
        repo = ex.matching("dnf config-manager --add-repo https://repo.invalid/ceph")
        assert sorted(nid for nid, _ in repo) == ["node1", "node2", "node3"]
        assert ex.matching("dnf install -y cephadm") == [
            ("node1", "dnf install -y cephadm")
        ]

    def test_login_on_every_node(self, ex):
        cluster = make_cluster()
        config = {
            "registries": {"registry.invalid": {"username": "u", "password": SECRET}}
        }
        bs.login_registries(cluster, build(), options(cluster), config)
        assert sorted(nid for nid, _ in ex.matching("podman login")) == [
            "node1",
            "node2",
            "node3",
        ]

    def test_login_uses_the_bootstrap_registry_override(self, ex):
        cluster = make_cluster()
        config = {"registries": {"other.invalid": {"username": "u", "password": "p"}}}
        opts = options(cluster, bootstrap_registry="other.invalid")
        bs.login_registries(cluster, build(), opts, config)
        assert all("other.invalid" in cmd for _, cmd in ex.matching("podman login"))

    def test_login_is_skipped_without_credentials(self, ex):
        cluster = make_cluster()
        bs.login_registries(cluster, build(), options(cluster), {})
        assert ex.calls == []

    def test_login_is_skipped_without_a_registry_host(self, ex):
        cluster = make_cluster()
        bs.login_registries(
            cluster, build(ceph_base_image="ceph/ceph:1"), options(cluster), {}
        )
        assert ex.calls == []

    def test_login_failure_does_not_expose_the_password(self, ex):
        cluster = make_cluster()
        ex.handlers.insert(
            0,
            lambda node, cmd: ("", "denied " + SECRET, 1) if "podman" in cmd else None,
        )
        config = {
            "registries": {"registry.invalid": {"username": "u", "password": SECRET}}
        }
        with pytest.raises(NodeError) as exc:
            bs.login_registries(cluster, build(), options(cluster), config)
        assert SECRET not in str(exc.value)

    def test_failed_secret_bearing_commands_do_not_log_their_output(self, ex, caplog):
        cluster = make_cluster()
        ex.handlers.insert(
            0,
            lambda node, cmd: (
                ("", "denied " + SECRET, 1)
                if "podman login" in cmd or cmd.startswith("cephadm")
                else None
            ),
        )
        config = {
            "registries": {"registry.invalid": {"username": "u", "password": SECRET}}
        }
        caplog.set_level("DEBUG")
        with pytest.raises(NodeError):
            bs.login_registries(cluster, build(), options(cluster), config)
        with pytest.raises(NodeError):
            bs.run_bootstrap(cluster.get_node_by_id("node1"), options(cluster), build())
        assert SECRET not in caplog.text

    def test_run_bootstrap_without_config_file(self, ex):
        cluster = make_cluster()
        bs.run_bootstrap(cluster.get_node_by_id("node1"), options(cluster), build())
        assert len(ex.calls) == 1
        assert ex.calls[0][1].startswith("cephadm --image")

    def test_run_bootstrap_writes_and_removes_the_config_file(self, ex):
        cluster = make_cluster()
        opts = options(cluster, bootstrap_config={"global": {"a": "1"}})
        bs.run_bootstrap(cluster.get_node_by_id("node1"), opts, build())
        commands = ex.commands("node1")
        assert "[global]" in commands[0] and "chmod 600" in commands[0]
        assert f"--config {bs.BOOTSTRAP_CONFIG_FILE}" in commands[1]
        assert commands[2] == f"rm -f {bs.BOOTSTRAP_CONFIG_FILE}"

    def test_config_file_is_removed_when_the_bootstrap_fails(self, ex):
        cluster = make_cluster()
        ex.handlers.insert(
            0, lambda node, cmd: ("", "", 1) if cmd.startswith("cephadm") else None
        )
        opts = options(cluster, bootstrap_config={"global": {"a": "1"}})
        with pytest.raises(NodeError, match="cephadm bootstrap failed on node node1"):
            bs.run_bootstrap(cluster.get_node_by_id("node1"), opts, build())
        assert ex.commands("node1")[-1].startswith("rm -f")

    def test_bootstrap_failure_message_has_no_output(self, ex):
        cluster = make_cluster()
        ex.handlers.insert(
            0, lambda node, cmd: ("", SECRET, 1) if cmd.startswith("cephadm") else None
        )
        with pytest.raises(NodeError) as exc:
            bs.run_bootstrap(cluster.get_node_by_id("node1"), options(cluster), build())
        assert SECRET not in str(exc.value)

    def test_ssh_key_goes_to_the_other_nodes(self, ex):
        cluster = make_cluster()
        bs.distribute_ssh_key(cluster, cluster.get_node_by_id("node1"))
        targets = ex.matching("authorized_keys")
        assert sorted(nid for nid, _ in targets) == ["node2", "node3"]
        assert all(PUBKEY in cmd for _, cmd in targets)

    def test_unexpected_public_key_is_refused(self, ex):
        cluster = make_cluster()
        ex.handlers.insert(
            0,
            lambda node, cmd: (
                ("ssh-rsa A; rm -rf /\n", "", 0) if "ceph.pub" in cmd else None
            ),
        )
        with pytest.raises(NodeError, match="unexpected format"):
            bs.distribute_ssh_key(cluster, cluster.get_node_by_id("node1"))

    def test_ceph_files_are_copied_with_their_modes(self, ex):
        cluster = make_cluster()
        bs.copy_ceph_files(cluster, cluster.get_node_by_id("node1"))
        copies = ex.matching("chmod")
        assert sorted(nid for nid, _ in copies) == ["node2", "node3"]
        cmd = copies[0][1]
        assert "chmod 600 /etc/ceph/ceph.client.admin.keyring" in cmd
        assert "chmod 644 /etc/ceph/ceph.conf" in cmd


class TestImageSettings:
    def test_names_and_overrides(self):
        result = bs.image_settings(
            {
                "grafana": "r.invalid/g:1",
                "node-exporter": "r.invalid/n:1",
                "cephcsi": "x/y",
            },
            {"grafana": "r.invalid/g:2", "crimson": "x/c"},
        )
        assert result == {"grafana": "r.invalid/g:2", "node_exporter": "r.invalid/n:1"}

    def test_suffix_is_removed(self):
        assert bs.image_settings({"keepalived_image": "r.invalid/k:1"}, {}) == {
            "keepalived": "r.invalid/k:1"
        }

    @pytest.mark.parametrize("name", ["bad name", "Up", "a;b"])
    def test_unusable_name(self, name):
        with pytest.raises(ValidationError):
            bs.image_settings({name: "r.invalid/x:1"}, {})

    def test_unusable_image(self):
        with pytest.raises(ValidationError):
            bs.image_settings({"grafana": "x; rm"}, {})


class TestApplySettings:
    def test_images_network_and_settings(self, ex):
        cluster = make_cluster()
        for node in cluster:
            node.ipv4_subnet = "10.0.0.0/24"
        opts = options(
            cluster,
            settings=(CephSetting("mon", "mon_allow_pool_delete", "true"),),
            image_overrides={"grafana": "r.invalid/g:2"},
        )
        bs.apply_ceph_settings(
            cluster.get_node_by_id("node1"),
            cluster,
            build(images={"prometheus": "r.invalid/p:1"}),
            opts,
        )
        commands = ex.commands("node1")
        assert any(
            "mgr/cephadm/container_image_prometheus r.invalid/p:1" in c
            for c in commands
        )
        assert any(
            "mgr/cephadm/container_image_grafana r.invalid/g:2" in c for c in commands
        )
        assert any("global public_network 10.0.0.0/24" in c for c in commands)
        assert any("mon mon_allow_pool_delete true" in c for c in commands)
        assert not any("call-home" in c for c in commands)

    def test_ibm_accepts_call_home(self, ex):
        cluster = make_cluster()
        bs.apply_ceph_settings(
            cluster.get_node_by_id("node1"),
            cluster,
            build(flavor="ibm", release="9.1"),
            options(cluster),
        )
        assert ex.matching("orch accept call-home-enabled")


class TestBootstrapCluster:
    def test_step_order(self, ex):
        cluster = make_cluster()
        config = {
            "registries": {"registry.invalid": {"username": "u", "password": "p"}}
        }
        bs.bootstrap_cluster(cluster, build(), options(cluster), config)
        commands = ex.commands()

        def first(text):
            return next(i for i, c in enumerate(commands) if text in c)

        assert (
            first("add-repo")
            < first("dnf install -y cephadm")
            < first("podman login")
            < first("cephadm --image")
            < first("authorized_keys")
        )
