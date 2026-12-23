"""OS and host prerequisite installation for provisioned nodes.

Prepares RHEL 9 / 10, CentOS Stream 9 and Rocky 10 nodes using ``dnf``,
``podman``, ``chrony`` and ``firewalld``. Installs all required base and
client packages that do not come from the Ceph repository; Ceph repository
and container image configuration happen in a later stage.

Subscription-manager credentials (``cdn``/``stage``) and optional local
mirror repos are read from the ``--credentials`` mapping and are never
logged or placed in exception messages.
"""

import shlex
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Sequence, Tuple

from cephforge.core.exceptions import NodeError, SSHError, ValidationError
from cephforge.core.logger import get_logger
from cephforge.core.models import ClusterNode
from cephforge.core.ssh import run_on_nodes

log = get_logger("prereq")

BOOT_ID_FILE = "/proc/sys/kernel/random/boot_id"
CLOUD_INIT_READY_FILE = "/ceph-qa-ready"
CLOUD_INIT_POLL_INTERVAL = 15
CLOUD_INIT_WAIT_TIMEOUT = 1800
DEFAULT_MAX_SESSIONS = 150
REBOOT_POLL_INTERVAL = 10
REBOOT_TIMEOUT = 300

# Packages that do not come from the Ceph repository.
RPM_PACKAGES: Tuple[str, ...] = (
    "wget",
    "git-core",
    "python3-devel",
    "python3-pip",
    "chrony",
    "yum-utils",
    "net-tools",
    "lvm2",
    "podman",
    "rpcbind",
    "net-snmp-utils",
    "net-snmp",
    "kernel-modules-extra",
    "iproute-tc",
    "firewalld",
)

CLIENT_RPM_PACKAGES: Tuple[str, ...] = ("attr", "gcc")

_IPTABLES_DROP_RULES: Tuple[str, ...] = (
    "INPUT -j REJECT --reject-with icmp-host-prohibited",
)

# Devices of the IPv4 and IPv6 default routes, one per line, without repeats.
_DEFAULT_ROUTE_DEVICES_CMD = (
    "{ ip -4 route show default; ip -6 route show default; } 2>/dev/null | "
    "awk '{ for (i = 1; i < NF; i++) if ($i == \"dev\") print $(i + 1) }' | sort -u"
)
# Exit status of _NETEM_CHECK_CMD when the node has no default route at all.
_NO_DEFAULT_ROUTE_STATUS = 2
_NETEM_CHECK_CMD = (
    f"devices=$({_DEFAULT_ROUTE_DEVICES_CMD}); "
    f'[ -n "$devices" ] || exit {_NO_DEFAULT_ROUTE_STATUS}; '
    'for device in $devices; do tc qdisc show dev "$device" || exit 1; done'
)


@dataclass(frozen=True)
class PrereqPlan:
    """Resolved prerequisite installation plan handed to ``Provisioner``."""

    os_id: str
    version_id: str
    os_key: str
    repo_mode: str = "auto"
    os_upgrade: bool = True
    enable_fips: bool = False
    enable_firewall: bool = False
    cdn_repos: Tuple[str, ...] = ()
    stage_repos: Tuple[str, ...] = ()
    local_repos: Tuple[str, ...] = ()


def resolve_os_key(os_conf: Mapping[str, Any]) -> Tuple[str, str, str]:
    """Return ``(os_id, version_id, os_key)`` derived from ``--os-conf``.

    For example, ``id: rhel`` and ``version_id: 9.9`` yields
    ``("rhel", "9.9", "rhel-9")``.

    Raises:
        ValidationError: If ``id`` or ``version_id`` is missing or unusable.
    """
    raw_id = os_conf.get("id")
    raw_version = os_conf.get("version_id")
    if not raw_id or not str(raw_id).strip():
        raise ValidationError("The OS configuration is missing the 'id' field.")
    if raw_version is None or not str(raw_version).strip():
        raise ValidationError("The OS configuration is missing the 'version_id' field.")

    os_id = str(raw_id).strip().lower()
    version_id = str(raw_version).strip()
    major = version_id.split(".", 1)[0]
    if not major.isdigit():
        raise ValidationError(
            "The OS configuration 'version_id' must start with a numeric major version."
        )
    return os_id, version_id, f"{os_id}-{major}"


def _cred_root(credentials: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return ``credentials['globals']`` when present, else ``credentials``."""
    globals_section = credentials.get("globals")
    if isinstance(globals_section, Mapping):
        return globals_section
    return credentials


def get_subscription_creds(
    credentials: Mapping[str, Any], server: str
) -> Optional[Mapping[str, Any]]:
    """Return ``cdn`` or ``stage`` subscription-manager credentials if present."""
    root = _cred_root(credentials)
    entry = root.get(f"{server}_credentials")
    if isinstance(entry, Mapping) and entry.get("username") and entry.get("password"):
        return entry
    return None


def get_local_repos(credentials: Mapping[str, Any], os_key: str) -> Tuple[str, ...]:
    """Return local mirror repo URLs configured for ``os_key``."""
    root = _cred_root(credentials)
    repo_section = root.get("repo")
    if not isinstance(repo_section, Mapping):
        return ()
    local_section = repo_section.get("local")
    if not isinstance(local_section, Mapping):
        return ()
    items = local_section.get(os_key)
    if isinstance(items, (list, tuple)):
        return tuple(str(item).strip() for item in items if str(item).strip())
    return ()


def _parse_repo_list(value: Any, label: str) -> Tuple[str, ...]:
    """Parse a YAML list or comma-separated string into non-empty repo entries."""
    if value is None:
        return ()
    if isinstance(value, str):
        return tuple(item.strip() for item in value.split(",") if item.strip())
    if isinstance(value, (list, tuple)):
        return tuple(str(item).strip() for item in value if str(item).strip())
    raise ValidationError(
        f"{label} must be a list of strings or a comma-separated string."
    )


def resolve_repos(
    os_conf: Mapping[str, Any],
    custom_config: Mapping[str, str],
    credentials: Mapping[str, Any],
    os_key: str,
) -> Tuple[Tuple[str, ...], Tuple[str, ...], Tuple[str, ...]]:
    """Return ``(cdn_repos, stage_repos, local_repos)`` for a run.

    Values are read from ``os_conf["repos"]`` (``cdn``, ``stage``, ``local``).
    When ``repos.local`` is unset, falls back to ``repo.local.<os_key>`` in
    ``credentials``. ``--custom-config`` keys ``repos_cdn``, ``repos_stage``
    and ``repos_local`` (comma-separated) override the corresponding list.
    """
    repos_section = os_conf.get("repos")
    if repos_section is None:
        repos_section = {}
    elif not isinstance(repos_section, Mapping):
        raise ValidationError("The OS configuration 'repos' section must be a mapping.")

    if "repos_cdn" in custom_config:
        cdn_repos = _parse_repo_list(custom_config["repos_cdn"], "repos_cdn")
    else:
        cdn_repos = _parse_repo_list(repos_section.get("cdn"), "repos.cdn")

    if "repos_stage" in custom_config:
        stage_repos = _parse_repo_list(custom_config["repos_stage"], "repos_stage")
    else:
        stage_repos = _parse_repo_list(repos_section.get("stage"), "repos.stage")

    if "repos_local" in custom_config:
        local_repos = _parse_repo_list(custom_config["repos_local"], "repos_local")
    elif "local" in repos_section:
        local_repos = _parse_repo_list(repos_section.get("local"), "repos.local")
    else:
        local_repos = get_local_repos(credentials, os_key)

    return cdn_repos, stage_repos, local_repos


def is_client_only(node: ClusterNode) -> bool:
    """True when ``node`` carries only the ``client`` role."""
    roles = node.roles.to_list(exclude_pool=True)
    return len(roles) == 1 and roles[0] == "client"


def _ready_file_exists(node: ClusterNode) -> bool:
    """True when the ready marker of the first boot is present on ``node``."""
    _, _, status = node.exec_command(f"test -f {CLOUD_INIT_READY_FILE}", check_ec=False)
    return status == 0


def _cloud_init_running(node: ClusterNode) -> bool:
    """True while ``cloud-init`` on ``node`` still reports ``running``.

    Nodes without cloud-init report nothing and are treated as finished.
    """
    out, _, _ = node.exec_command("cloud-init status", check_ec=False)
    return "running" in out.lower()


def wait_for_cloud_init(
    node: ClusterNode,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Wait until ``/ceph-qa-ready`` exists on ``node``.

    The marker is created by the cloud-init of the OS configuration and by
    the OneCloud bootstrap. Images that never create it (OneCloud ignores
    user data and only touches the marker when a bootstrap key is used) must
    not block the run: once cloud-init is no longer running the wait ends
    with a warning instead of running into the timeout.

    Raises:
        NodeError: If cloud-init is still running after the timeout.
    """
    log.info("Waiting for cloud-init on %s (%s)", node.id, node.hostname)
    deadline = time.monotonic() + CLOUD_INIT_WAIT_TIMEOUT
    while True:
        if _ready_file_exists(node):
            return
        if not _cloud_init_running(node):
            # The marker may have appeared while cloud-init was finishing.
            if _ready_file_exists(node):
                return
            log.warning(
                "%s was not created on %s and cloud-init is no longer running; "
                "continuing without it",
                CLOUD_INIT_READY_FILE,
                node.id,
            )
            return
        if time.monotonic() >= deadline:
            raise NodeError(
                f"cloud-init did not finish on {node.id} ({node.hostname}) "
                f"within {CLOUD_INIT_WAIT_TIMEOUT} seconds."
            )
        sleep_fn(CLOUD_INIT_POLL_INTERVAL)


def configure_sshd(node: ClusterNode) -> None:
    """Set ``MaxSessions 150`` in ``/etc/ssh/sshd_config`` and restart ``sshd``."""
    cmd = (
        "sed -i '/MaxSessions*/d' /etc/ssh/sshd_config && "
        f"echo 'MaxSessions {DEFAULT_MAX_SESSIONS}' >> /etc/ssh/sshd_config && "
        "systemctl restart sshd"
    )
    node.exec_command(cmd, as_root=True)


def _register_subscription(node: ClusterNode, creds: Mapping[str, Any]) -> bool:
    """Register ``node`` with subscription-manager using ``creds``."""
    parts = [
        "subscription-manager register",
        "--force",
        f"--username {shlex.quote(str(creds['username']))}",
        f"--password {shlex.quote(str(creds['password']))}",
    ]
    if creds.get("serverurl"):
        parts.append(f"--serverurl {shlex.quote(str(creds['serverurl']))}")
    if creds.get("baseurl"):
        parts.append(f"--baseurl {shlex.quote(str(creds['baseurl']))}")
    _, _, status = node.exec_command(" ".join(parts), check_ec=False, as_root=True)
    return status == 0


def _enable_rhel_repos(
    node: ClusterNode, version_id: str, repos: Sequence[str]
) -> None:
    """Set the RHEL release version and enable the configured repositories.

    The release is only pinned for an exact minor version: subscription-
    manager rejects a release that is not in its release list, and a major
    version alone (``9``, ``10``) never is.
    """
    if not repos:
        log.warning(
            "No subscription repositories configured for %s (%s); skipping repo enable",
            node.id,
            version_id,
        )
        return
    _, _, minor = version_id.partition(".")
    if minor.isdigit():
        node.exec_command(
            f"subscription-manager release --set {shlex.quote(version_id)}",
            as_root=True,
        )
    else:
        log.info(
            "version_id %s has no minor version; leaving the subscription-manager "
            "release unset on %s",
            version_id,
            node.id,
        )
    flags = " ".join(f"--enable={shlex.quote(repo)}" for repo in repos)
    node.exec_command(f"subscription-manager repos {flags}", as_root=True)


def _add_local_repos(node: ClusterNode, repos: Sequence[str]) -> None:
    """Add local mirror repositories via ``dnf config-manager``."""
    for repo in repos:
        node.exec_command(
            f"dnf config-manager --add-repo {shlex.quote(repo)}",
            as_root=True,
        )


def configure_os_repos(
    node: ClusterNode, plan: PrereqPlan, credentials: Mapping[str, Any]
) -> None:
    """Configure OS repositories on ``node`` according to ``plan.repo_mode``."""
    mode = plan.repo_mode
    if mode == "local":
        if not plan.local_repos:
            raise ValidationError(
                f"--repo-mode local requires local repositories for {plan.os_key} "
                "in --credentials."
            )
        _add_local_repos(node, plan.local_repos)
        return

    if mode in ("cdn", "stage"):
        creds = get_subscription_creds(credentials, mode)
        if not creds:
            raise ValidationError(
                f"--repo-mode {mode} requires {mode}_credentials in --credentials."
            )
        if not _register_subscription(node, creds):
            raise NodeError(f"Failed to register {node.id} with {mode} subscription.")
        repos = plan.cdn_repos if mode == "cdn" else plan.stage_repos
        _enable_rhel_repos(node, plan.version_id, repos)
        return

    # auto mode: RHEL uses cdn/stage if configured; any OS then falls back to
    # the local mirrors if configured, else nothing is changed.
    if plan.os_id == "rhel":
        for server, repos in (
            ("cdn", plan.cdn_repos),
            ("stage", plan.stage_repos),
        ):
            creds = get_subscription_creds(credentials, server)
            if creds and _register_subscription(node, creds):
                _enable_rhel_repos(node, plan.version_id, repos)
                return
    if plan.local_repos:
        _add_local_repos(node, plan.local_repos)
        return
    log.info("No OS subscription/local repo action needed on %s", node.id)


def install_packages(node: ClusterNode, plan: PrereqPlan) -> None:
    """Upgrade OS packages (optional) and install prerequisite RPMs."""
    if plan.os_upgrade:
        node.exec_command("dnf -y upgrade", check_ec=False, as_root=True)
    else:
        log.info("Skipping OS upgrade on %s (os-upgrade=false)", node.id)

    packages = " ".join(RPM_PACKAGES)
    node.exec_command(
        f"dnf install --setopt install_weak_deps=False -y {packages}",
        as_root=True,
    )

    if is_client_only(node):
        client_pkgs = " ".join(CLIENT_RPM_PACKAGES)
        node.exec_command(f"dnf install -y {client_pkgs}", as_root=True)
        node.exec_command("pip3 install crefi", as_root=True)

    node.exec_command("dnf clean all", as_root=True)


def _read_boot_id(node: ClusterNode) -> str:
    """Return the boot id of ``node``, or '' when it cannot be read."""
    try:
        out, _, status = node.exec_command(
            f"cat {BOOT_ID_FILE}", check_ec=False, as_root=True
        )
    except SSHError:
        return ""
    return out.strip() if status == 0 else ""


def _rebooted(node: ClusterNode, boot_id: str) -> bool:
    """True once ``node`` answers again with a boot id other than ``boot_id``."""
    try:
        node.connect(root=True)
    except SSHError:
        return False
    if not boot_id:
        return True
    current = _read_boot_id(node)
    if current and current != boot_id:
        return True
    # The sshd of the system that is still shutting down answered.
    node.close()
    return False


def _reboot_and_reconnect(
    node: ClusterNode,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Reboot ``node`` and wait until it is up again.

    sshd keeps accepting connections for a while after ``reboot`` is issued,
    so a successful reconnect alone does not mean that the node came back:
    the boot id in ``/proc/sys/kernel/random/boot_id`` changes with every
    boot and tells the old system from the new one.

    Raises:
        NodeError: If the node does not come back within the timeout.
    """
    log.info("Rebooting %s (%s)", node.id, node.hostname)
    boot_id = _read_boot_id(node)
    if not boot_id:
        log.warning(
            "The boot id of %s could not be read; the reboot is detected by the "
            "SSH reconnect alone",
            node.id,
        )
    node.exec_command("reboot", check_ec=False, as_root=True)
    node.close()
    deadline = time.monotonic() + REBOOT_TIMEOUT
    while True:
        sleep_fn(REBOOT_POLL_INTERVAL)
        if _rebooted(node, boot_id):
            return
        if time.monotonic() >= deadline:
            raise NodeError(
                f"Node {node.id} ({node.hostname}) did not reconnect after reboot."
            )


def ensure_netem_qdisc(
    node: ClusterNode,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Reboot ``node`` only when ``netem`` qdisc is not loaded on default route.

    Every device with a default route is checked, IPv4 and IPv6, so that
    IPv6-only nodes and nodes with more than one default route are not
    rebooted needlessly.
    """
    out, _, status = node.exec_command(
        _NETEM_CHECK_CMD,
        check_ec=False,
        as_root=True,
    )
    if status == _NO_DEFAULT_ROUTE_STATUS:
        log.warning("No default route on %s; skipping the netem qdisc check", node.id)
        return
    if status == 0 and "netem" in out:
        return
    log.info("netem qdisc not loaded on %s; rebooting", node.id)
    _reboot_and_reconnect(node, sleep_fn=sleep_fn)


def configure_system(
    node: ClusterNode,
    plan: PrereqPlan,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Configure chrony, iptables, optional FIPS, optional firewall and coredump."""
    node.exec_command("systemctl enable --now chronyd", check_ec=False, as_root=True)

    for rule in _IPTABLES_DROP_RULES:
        node.exec_command(
            f"$(which iptables) -D {rule} 2>/dev/null",
            check_ec=False,
            as_root=True,
        )

    if plan.enable_fips:
        node.exec_command("fips-mode-setup --enable", as_root=True)
        _reboot_and_reconnect(node, sleep_fn=sleep_fn)
        out, _, status = node.exec_command(
            "fips-mode-setup --check", check_ec=False, as_root=True
        )
        if status != 0 or "enabled" not in out.lower():
            raise NodeError(f"FIPS mode is not enabled on {node.id} after reboot.")
        log.info("FIPS mode enabled on %s", node.id)

    if plan.enable_firewall:
        node.exec_command("systemctl start firewalld", as_root=True)
        out, _, status = node.exec_command(
            "systemctl is-active firewalld", check_ec=False, as_root=True
        )
        if status != 0 or out.strip() != "active":
            raise NodeError(f"firewalld is not active on {node.id}.")
        log.info("firewalld is active on %s", node.id)

    node.exec_command(
        "mkdir -p /etc/systemd/coredump.conf.d && "
        "systemctl enable --now systemd-coredump.socket",
        check_ec=False,
        as_root=True,
    )


def install_prereq_node(
    node: ClusterNode,
    plan: PrereqPlan,
    credentials: Mapping[str, Any],
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Run all OS/host prerequisite steps on one node."""
    wait_for_cloud_init(node, sleep_fn=sleep_fn)
    configure_sshd(node)
    configure_os_repos(node, plan, credentials)
    install_packages(node, plan)
    ensure_netem_qdisc(node, sleep_fn=sleep_fn)
    configure_system(node, plan, sleep_fn=sleep_fn)


def run_prereq(
    nodes: Sequence[ClusterNode],
    plan: PrereqPlan,
    credentials: Mapping[str, Any],
    max_workers: Optional[int] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Install prerequisites concurrently on ``nodes``."""
    run_on_nodes(
        nodes,
        lambda node: install_prereq_node(node, plan, credentials, sleep_fn=sleep_fn),
        "Prerequisite installation",
        max_workers,
    )
