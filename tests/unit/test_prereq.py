"""Unit tests for OS/host prerequisite installation and provision up wiring."""

from unittest.mock import MagicMock

import pytest

from cephforge import cli
from cephforge.cli.provision import up
from cephforge.core.config import parse_bool_flag
from cephforge.core.exceptions import NodeError, SSHError, ValidationError
from cephforge.core.models import ClusterNode
from cephforge.providers import prereq


def _make_node(roles=None):
    node = ClusterNode(
        id="node1",
        hostname="node1.example.invalid",
        ipv4_address="192.0.2.10",
        username="cephuser",
        roles=roles or ["mon"],
    )
    node.exec_command = MagicMock(return_value=("", "", 0))
    node.connect = MagicMock()
    node.close = MagicMock()
    return node


def _boot_ids(ids):
    """Return a callable yielding each boot id once, then repeating the last."""
    remaining = list(ids)

    def next_boot_id():
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    return next_boot_id


def _netem_absent_exec(boot_ids):
    """exec_command stub: netem is missing and the boot id changes on reboot."""
    next_boot_id = _boot_ids(boot_ids)

    def fake_exec(cmd, **kwargs):
        if prereq.BOOT_ID_FILE in cmd:
            return (f"{next_boot_id()}\n", "", 0)
        if "tc qdisc show" in cmd:
            return ("qdisc fq_codel 0: root", "", 0)
        return ("", "", 0)

    return fake_exec


def _base_argv(tmp_path, *extra):
    topo = tmp_path / "topo.yaml"
    os_conf = tmp_path / "os.yaml"
    creds = tmp_path / "creds.yaml"
    if not topo.exists():
        topo.write_text(
            "apiVersion: cephforge.io/v1alpha1\n"
            "kind: Topology\n"
            "metadata:\n"
            "  name: test\n"
            "spec:\n"
            "  ceph-cluster:\n"
            "    - name: ceph\n"
            "      nodes:\n"
            "        node1:\n"
            "          role: [mon]\n",
            encoding="utf-8",
        )
    if not os_conf.exists():
        os_conf.write_text(
            "version_id: 9.9\nid: rhel\ninstance:\n  create:\n    image-name: rhel-9\n",
            encoding="utf-8",
        )
    if not creds.exists():
        creds.write_text("{}\n", encoding="utf-8")
    return [
        "provision",
        "up",
        "--topology",
        str(topo),
        "--os-conf",
        str(os_conf),
        "--output-cluster-conf",
        str(tmp_path / "out.yaml"),
        "--provider",
        "ibmc",
        "--env",
        "test",
        "--credentials",
        str(creds),
        *extra,
    ]


class TestBoolFlag:
    @pytest.mark.parametrize("raw", ["yes", "YES", "1", "true", "True", True])
    def test_truthy_values(self, raw):
        assert parse_bool_flag(raw) is True

    @pytest.mark.parametrize("raw", ["no", "NO", "0", "false", "False", False])
    def test_falsy_values(self, raw):
        assert parse_bool_flag(raw) is False

    @pytest.mark.parametrize("raw", ["maybe", "2", "", "on"])
    def test_invalid_values(self, raw):
        with pytest.raises(ValidationError):
            parse_bool_flag(raw, "--os-upgrade")


class TestOsKey:
    def test_resolve_os_key_rhel_9_and_10(self):
        assert prereq.resolve_os_key({"id": "rhel", "version_id": 9.9}) == (
            "rhel",
            "9.9",
            "rhel-9",
        )
        assert prereq.resolve_os_key({"id": "RHEL", "version_id": "10.2"}) == (
            "rhel",
            "10.2",
            "rhel-10",
        )

    def test_resolve_os_key_missing_fields(self):
        with pytest.raises(ValidationError):
            prereq.resolve_os_key({"version_id": 9.9})
        with pytest.raises(ValidationError):
            prereq.resolve_os_key({"id": "rhel"})
        with pytest.raises(ValidationError):
            prereq.resolve_os_key({"id": "rhel", "version_id": "latest"})


class TestCliValidation:
    def test_defaults(self, tmp_path):
        args = cli.build_parser().parse_args(_base_argv(tmp_path))
        inputs = up.validate_inputs(args)
        assert inputs.prereq is not None
        assert inputs.prereq.repo_mode == "auto"
        assert inputs.prereq.os_upgrade is True
        assert inputs.prereq.enable_fips is False
        assert inputs.prereq.enable_firewall is False

    def test_bool_and_repo_mode_overrides(self, tmp_path):
        argv = _base_argv(
            tmp_path,
            "--os-upgrade",
            "0",
            "--enable-fips",
            "1",
            "--enable-firewall",
            "true",
            "--repo-mode",
            "stage",
        )
        inputs = up.validate_inputs(cli.build_parser().parse_args(argv))
        assert inputs.prereq is not None
        assert inputs.prereq.os_upgrade is False
        assert inputs.prereq.enable_fips is True
        assert inputs.prereq.enable_firewall is True
        assert inputs.prereq.repo_mode == "stage"


class TestCloudInitWait:
    def test_returns_as_soon_as_the_marker_exists(self):
        node = _make_node()
        prereq.wait_for_cloud_init(node, sleep_fn=lambda _: None)
        assert prereq.CLOUD_INIT_READY_FILE in node.exec_command.call_args.args[0]

    def test_waits_while_cloud_init_runs(self):
        node = _make_node()
        states = iter([1, 1, 0])

        def fake_exec(cmd, **kwargs):
            if "cloud-init status" in cmd:
                return ("status: running\n", "", 0)
            return ("", "", next(states))

        node.exec_command.side_effect = fake_exec
        prereq.wait_for_cloud_init(node, sleep_fn=lambda _: None)

    def test_does_not_block_when_the_marker_never_appears(self):
        """OneCloud without a bootstrap key never creates the marker."""
        node = _make_node()

        def fake_exec(cmd, **kwargs):
            if "cloud-init status" in cmd:
                return ("status: done\n", "", 0)
            return ("", "", 1)

        node.exec_command.side_effect = fake_exec
        prereq.wait_for_cloud_init(node, sleep_fn=lambda _: None)

    def test_times_out_while_cloud_init_keeps_running(self, monkeypatch):
        node = _make_node()

        def fake_exec(cmd, **kwargs):
            if "cloud-init status" in cmd:
                return ("status: running\n", "", 0)
            return ("", "", 1)

        node.exec_command.side_effect = fake_exec
        monkeypatch.setattr(prereq, "CLOUD_INIT_WAIT_TIMEOUT", 0)
        with pytest.raises(NodeError):
            prereq.wait_for_cloud_init(node, sleep_fn=lambda _: None)


class TestResolveRepos:
    def test_reads_repos_from_os_conf(self):
        os_conf = {
            "repos": {
                "cdn": ["r1", "r2"],
                "stage": ["s1"],
                "local": ["https://mirror.example.invalid/baseos.repo"],
            }
        }
        assert prereq.resolve_repos(os_conf, {}, {}, "rhel-9") == (
            ("r1", "r2"),
            ("s1",),
            ("https://mirror.example.invalid/baseos.repo",),
        )

    def test_custom_config_overrides_os_conf(self):
        os_conf = {"repos": {"cdn": ["r1"], "stage": ["s1"], "local": ["l1"]}}
        custom = {
            "repos_cdn": "c1, c2",
            "repos_stage": "st1",
            "repos_local": "https://override.example.invalid/r.repo",
        }
        assert prereq.resolve_repos(os_conf, custom, {}, "rhel-9") == (
            ("c1", "c2"),
            ("st1",),
            ("https://override.example.invalid/r.repo",),
        )

    def test_local_falls_back_to_credentials(self):
        creds = {
            "repositories": {
                "local": {"rhel-9": ["https://cred.example.invalid/baseos.repo"]}
            }
        }
        assert prereq.resolve_repos({}, {}, creds, "rhel-9") == (
            (),
            (),
            ("https://cred.example.invalid/baseos.repo",),
        )

    def test_legacy_local_repo_format_is_ignored(self):
        creds = {
            "globals": {
                "repo": {
                    "local": {"rhel-9": ["https://cred.example.invalid/baseos.repo"]}
                }
            },
            "repo": {"local": {"rhel-9": ["https://cred.example.invalid/baseos.repo"]}},
        }
        assert prereq.resolve_repos({}, {}, creds, "rhel-9") == ((), (), ())

    def test_local_repos_of_other_os_are_not_used(self):
        creds = {"repositories": {"local": {"rhel-10": ["https://x.example.invalid"]}}}
        assert prereq.resolve_repos({}, {}, creds, "rhel-9") == ((), (), ())

    def test_invalid_repos_section_raises(self):
        with pytest.raises(ValidationError):
            prereq.resolve_repos({"repos": ["bad"]}, {}, {}, "rhel-9")


class TestPrereqExecution:
    def test_release_is_pinned_only_for_an_exact_minor_version(self):
        node = _make_node()
        prereq._enable_rhel_repos(
            node, "9.6", ("rhel-9-for-x86_64-appstream-eus-rpms",)
        )
        cmds = [call.args[0] for call in node.exec_command.call_args_list]
        assert any("subscription-manager release --set 9.6" in c for c in cmds)

        node = _make_node()
        prereq._enable_rhel_repos(node, "9", ("rhel-9-for-x86_64-baseos-rpms",))
        cmds = [call.args[0] for call in node.exec_command.call_args_list]
        assert not any("subscription-manager release" in c for c in cmds)
        assert any("rhel-9-for-x86_64-baseos-rpms" in c for c in cmds)

    def test_auto_mode_falls_back_to_local_repos_for_any_os(self):
        node = _make_node()
        plan = prereq.PrereqPlan(
            os_id="centos",
            version_id="9",
            os_key="centos-9",
            repo_mode="auto",
            local_repos=("https://example.invalid/baseos.repo",),
        )
        prereq.configure_os_repos(node, plan, {})
        cmds = [call.args[0] for call in node.exec_command.call_args_list]
        assert any("dnf config-manager --add-repo" in c for c in cmds)

    def test_configure_os_repos_modes(self):
        node = _make_node()
        plan = prereq.PrereqPlan(
            os_id="rhel", version_id="9.9", os_key="rhel-9", repo_mode="auto"
        )
        prereq.configure_os_repos(node, plan, {})
        node.exec_command.assert_not_called()

        plan_cdn = prereq.PrereqPlan(
            os_id="rhel",
            version_id="9.6",
            os_key="rhel-9",
            repo_mode="cdn",
            cdn_repos=("rhel-9-for-x86_64-appstream-eus-rpms",),
        )
        with pytest.raises(ValidationError):
            prereq.configure_os_repos(node, plan_cdn, {})

        legacy = {
            "globals": {
                "cdn_credentials": {"username": "u", "password": "secret-password"}
            },
            "cdn_credentials": {"username": "u", "password": "secret-password"},
        }
        with pytest.raises(ValidationError):
            prereq.configure_os_repos(node, plan_cdn, legacy)

        creds = {
            "subscription-manager": {
                "cdn": {"username": "u", "password": "secret-password"}
            }
        }
        prereq.configure_os_repos(node, plan_cdn, creds)
        cmds = [call.args[0] for call in node.exec_command.call_args_list]
        assert any("subscription-manager register" in c for c in cmds)
        assert any("rhel-9-for-x86_64-appstream-eus-rpms" in c for c in cmds)

        node = _make_node()
        plan_local = prereq.PrereqPlan(
            os_id="rhel",
            version_id="9.9",
            os_key="rhel-9",
            repo_mode="local",
            local_repos=("https://example.invalid/baseos.repo",),
        )
        prereq.configure_os_repos(node, plan_local, {})
        cmds = [call.args[0] for call in node.exec_command.call_args_list]
        assert any("dnf config-manager --add-repo" in c for c in cmds)

    def test_stage_mode_uses_stage_subscription_credentials(self):
        node = _make_node()
        plan = prereq.PrereqPlan(
            os_id="rhel",
            version_id="9.6",
            os_key="rhel-9",
            repo_mode="stage",
            stage_repos=("rhel-9-for-x86_64-baseos-rpms",),
        )
        only_cdn = {"subscription-manager": {"cdn": {"username": "u", "password": "p"}}}
        with pytest.raises(ValidationError):
            prereq.configure_os_repos(node, plan, only_cdn)

        creds = {"subscription-manager": {"stage": {"username": "u", "password": "p"}}}
        prereq.configure_os_repos(node, plan, creds)
        cmds = [call.args[0] for call in node.exec_command.call_args_list]
        assert any("subscription-manager register" in c for c in cmds)

    def test_install_packages_client_and_skip_upgrade(self):
        node = _make_node(roles=["client"])
        plan = prereq.PrereqPlan(
            os_id="rhel", version_id="9.9", os_key="rhel-9", os_upgrade=False
        )
        prereq.install_packages(node, plan)
        cmds = [call.args[0] for call in node.exec_command.call_args_list]
        assert not any("dnf -y upgrade" in c for c in cmds)
        assert any("dnf install --setopt install_weak_deps=False" in c for c in cmds)
        assert any("attr gcc" in c for c in cmds)
        assert any("pip3 install crefi" in c for c in cmds)

    def test_ensure_netem_qdisc_reboot_only_when_absent(self):
        node = _make_node()
        node.exec_command.return_value = ("qdisc netem 8001: root", "", 0)
        prereq.ensure_netem_qdisc(node, sleep_fn=lambda _: None)
        node.connect.assert_not_called()

        node = _make_node()
        node.exec_command.side_effect = _netem_absent_exec(["old-boot", "new-boot"])
        node.connect.side_effect = [SSHError("down"), None]
        prereq.ensure_netem_qdisc(node, sleep_fn=lambda _: None)
        assert node.connect.call_count == 2

    def test_ensure_netem_qdisc_checks_every_default_route_device(self):
        node = _make_node()
        node.exec_command.return_value = ("qdisc netem 8001: root", "", 0)
        prereq.ensure_netem_qdisc(node, sleep_fn=lambda _: None)
        cmd = node.exec_command.call_args.args[0]
        assert "ip -4 route show default" in cmd
        assert "ip -6 route show default" in cmd

    def test_ensure_netem_qdisc_without_default_route_does_not_reboot(self):
        node = _make_node()
        node.exec_command.return_value = ("", "", 2)
        prereq.ensure_netem_qdisc(node, sleep_fn=lambda _: None)
        node.connect.assert_not_called()

    def test_reboot_waits_for_a_new_boot_id(self):
        node = _make_node()
        # The sshd of the system that is still shutting down answers twice
        # with the old boot id before the node really comes back.
        node.exec_command.side_effect = _netem_absent_exec(
            ["old-boot", "old-boot", "old-boot", "new-boot"]
        )
        prereq.ensure_netem_qdisc(node, sleep_fn=lambda _: None)
        assert node.connect.call_count == 3
        # Every connection to the system that was still going down is dropped.
        assert node.close.call_count == 3

    def test_reboot_times_out_when_the_node_never_comes_back(self, monkeypatch):
        node = _make_node()
        node.exec_command.side_effect = _netem_absent_exec(["old-boot"])
        monkeypatch.setattr(prereq, "REBOOT_TIMEOUT", 0)
        with pytest.raises(NodeError):
            prereq.ensure_netem_qdisc(node, sleep_fn=lambda _: None)

    def test_configure_system_fips_and_firewall(self):
        node = _make_node()
        next_boot_id = _boot_ids(["old-boot", "new-boot"])

        def fake_exec(cmd, **kwargs):
            if prereq.BOOT_ID_FILE in cmd:
                return (next_boot_id(), "", 0)
            if "fips-mode-setup --check" in cmd:
                return ("FIPS mode is enabled.", "", 0)
            if "systemctl is-active firewalld" in cmd:
                return ("active\n", "", 0)
            return ("", "", 0)

        node.exec_command.side_effect = fake_exec
        plan = prereq.PrereqPlan(
            os_id="rhel",
            version_id="9.9",
            os_key="rhel-9",
            enable_fips=True,
            enable_firewall=True,
        )
        prereq.configure_system(node, plan, sleep_fn=lambda _: None)
        cmds = [call.args[0] for call in node.exec_command.call_args_list]
        assert any("fips-mode-setup --enable" in c for c in cmds)
        assert any("systemctl start firewalld" in c for c in cmds)

    def test_configure_system_fips_failure_raises(self):
        node = _make_node()
        next_boot_id = _boot_ids(["old-boot", "new-boot"])

        def fake_exec(cmd, **kwargs):
            if prereq.BOOT_ID_FILE in cmd:
                return (next_boot_id(), "", 0)
            return ("FIPS mode is disabled.", "", 0)

        node.exec_command.side_effect = fake_exec
        plan = prereq.PrereqPlan(
            os_id="rhel", version_id="9.9", os_key="rhel-9", enable_fips=True
        )
        with pytest.raises(NodeError):
            prereq.configure_system(node, plan, sleep_fn=lambda _: None)
