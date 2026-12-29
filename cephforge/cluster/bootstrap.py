"""Bootstrap a Ceph cluster with ``cephadm`` on provisioned nodes.

Steps of :func:`bootstrap_cluster` for one cluster:

1. add the Ceph repository on every node and install ``cephadm`` on the
   installer node;
2. ``podman login`` on every node for the registry of the Ceph image, with the
   credentials of the ``registries`` section of the configuration;
3. ``cephadm bootstrap`` on the installer node;
4. authorize the key ``/etc/ceph/ceph.pub`` for root on the other nodes and
   copy ``ceph.conf``, the admin keyring and ``ceph.pub`` to every node;
5. set the dashboard password, if one was given;
6. set the images of the build, the public network and the settings of the
   topology with ``ceph config set``.

Every value that reaches a command is quoted with :func:`shlex.quote`.
Secrets (registry and dashboard passwords, the admin keyring) are sent on the
standard input of a command, never in the command line, where the process list
of the node would show them. They are never logged or placed in messages.
"""

import re
import shlex
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from cephforge.cluster.build import ResolvedBuild, validate_image
from cephforge.cluster.options import DEFAULT_DASHBOARD_USER, BootstrapOptions
from cephforge.core.exceptions import NodeError, ValidationError
from cephforge.core.logger import get_logger
from cephforge.core.models import Cluster, ClusterNode
from cephforge.core.ssh import run_on_nodes

log = get_logger("bootstrap")

CEPH_DIR = "/etc/ceph"
CEPH_CONF = f"{CEPH_DIR}/ceph.conf"
ADMIN_KEYRING = f"{CEPH_DIR}/ceph.client.admin.keyring"
CEPH_PUB = f"{CEPH_DIR}/ceph.pub"
BOOTSTRAP_CONFIG_FILE = "/root/.cephforge-bootstrap.conf"
DASHBOARD_PASSWORD_FILE = "/root/.cephforge-dashboard-password"  # noqa: S105 - a path
BOOTSTRAP_TIMEOUT = 900
COMMAND_TIMEOUT = 600
IBM_LICENSE_RELEASE = (9, 1)

# Images of the manifest that are not container images of cephadm services.
IGNORED_IMAGES = ("cephcsi", "nvmeof_cli", "crimson")

_PUBLIC_KEY_RE = re.compile(
    r"^(ssh-[a-z0-9-]+|ecdsa-[a-z0-9-]+|sk-[a-z0-9@.-]+) [A-Za-z0-9+/=]+( [^\r\n]*)?$"
)
_SERVICE_NAME_RE = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)*$")


def release_at_least(release: Optional[str], minimum: Tuple[int, ...]) -> bool:
    """Return True when the numeric ``release`` (``9.1``) is ``minimum`` or newer."""
    if not release:
        return False
    try:
        parts = tuple(int(part) for part in release.split("."))
    except ValueError:
        return False
    return parts >= minimum


def registry_host(image: str) -> Optional[str]:
    """Return the registry host of an image reference, None without one."""
    if "/" not in image:
        return None
    host = image.split("/", 1)[0]
    if "." in host or ":" in host or host == "localhost":
        return host
    return None


def registry_credentials(
    config: Mapping[str, Any], host: str
) -> Optional[Tuple[str, str]]:
    """Return ``(username, password)`` of ``registries.<host>`` or None."""
    registries = config.get("registries")
    if not isinstance(registries, Mapping):
        return None
    entry = registries.get(host)
    if not isinstance(entry, Mapping):
        return None
    username = entry.get("username")
    password = entry.get("password")
    if not username or not password:
        return None
    return str(username), str(password)


def build_registry_login_command(host: str, username: str) -> str:
    """Return the ``podman login`` command; the password comes on stdin."""
    return (
        f"podman login --username {shlex.quote(username)} --password-stdin "
        f"{shlex.quote(host)}"
    )


def write_file_command(path: str, mode: str) -> str:
    """Return a command that writes its stdin to ``path`` with ``mode``."""
    return f"umask 077 && cat > {shlex.quote(path)} && chmod {mode} {shlex.quote(path)}"


def render_ini(sections: Mapping[str, Mapping[str, str]]) -> str:
    """Return ``{section: {option: value}}`` as ceph.conf text."""
    lines: List[str] = []
    for section, options in sections.items():
        lines.append(f"[{section}]")
        lines.extend(f"{option} = {value}" for option, value in options.items())
        lines.append("")
    return "\n".join(lines)


def _run(
    node: ClusterNode,
    cmd: str,
    what: str,
    timeout: float = COMMAND_TIMEOUT,
    log_output: bool = True,
    stdin: Optional[str] = None,
) -> str:
    """Run ``cmd`` as root; fail with a message without command or output.

    The output of a failed command is logged at debug level unless
    ``log_output`` is False. Pass False when the command or its output can hold
    a secret (registry login, bootstrap, keyring): output cannot be reliably
    redacted, for example ``cephadm bootstrap`` prints a generated dashboard
    password.
    """
    out, err, status = node.exec_command(
        cmd, timeout=timeout, check_ec=False, as_root=True, stdin=stdin
    )
    if status != 0:
        if log_output:
            tail = "\n".join((err or out).strip().splitlines()[-20:])
            log.debug("%s failed on node %s: %s", what, node.id, tail)
        raise NodeError(
            f"{what} failed on node {node.id} with exit status {status}; see the "
            "log file (--log-level debug) for the output."
        )
    return out


def _ceph_command(args: Sequence[str]) -> str:
    return "cephadm shell -- ceph " + " ".join(shlex.quote(arg) for arg in args)


def setup_repo_and_cephadm(
    cluster: Cluster, installer: ClusterNode, build: ResolvedBuild
) -> None:
    """Add the Ceph repository on all nodes and install ``cephadm`` on the installer."""
    repo_cmd = f"dnf config-manager --add-repo {shlex.quote(build.ceph_repo_url)}"

    def add_repo(node: ClusterNode) -> None:
        _run(node, repo_cmd, "Adding the Ceph repository")

    run_on_nodes(list(cluster), add_repo, "Ceph repository")
    _run(installer, "dnf install -y cephadm", "Installing cephadm")


def login_registries(
    cluster: Cluster,
    build: ResolvedBuild,
    options: BootstrapOptions,
    config: Mapping[str, Any],
) -> None:
    """Run ``podman login`` on every node for the registry of the Ceph image.

    Without credentials for the host the login is skipped (anonymous pull).
    """
    host = options.bootstrap_registry or registry_host(build.ceph_base_image)
    if host is None:
        log.info("The Ceph image has no registry host; skipping registry login")
        return
    creds = registry_credentials(config, host)
    if creds is None:
        log.warning(
            "No credentials in the registries section for %s; images are "
            "pulled anonymously",
            host,
        )
        return
    username, password = creds
    cmd = build_registry_login_command(host, username)

    def login(node: ClusterNode) -> None:
        _run(node, cmd, f"Registry login to {host}", log_output=False, stdin=password)

    run_on_nodes(list(cluster), login, "Registry login")


def build_bootstrap_command(
    options: BootstrapOptions,
    build: ResolvedBuild,
    mon_ip: str,
    config_file: Optional[str] = None,
) -> str:
    """Return the ``cephadm bootstrap`` command line."""
    parts = [
        "cephadm",
        f"--image {shlex.quote(build.ceph_base_image)}",
        "bootstrap",
        f"--mon-ip {shlex.quote(mon_ip)}",
    ]
    if options.fsid:
        parts.append(f"--fsid {shlex.quote(options.fsid)}")
    if options.skip_dashboard:
        parts.append("--skip-dashboard")
    if options.skip_monitoring_stack:
        parts.append("--skip-monitoring-stack")
    if options.orphan_initial_daemons:
        parts.append("--orphan-initial-daemons")
    if options.ssl_dashboard_port is not None:
        parts.append(f"--ssl-dashboard-port {int(options.ssl_dashboard_port)}")
    if options.initial_dashboard_user:
        parts.append(
            f"--initial-dashboard-user {shlex.quote(options.initial_dashboard_user)}"
        )
    if options.cluster_network:
        parts.append(f"--cluster-network {shlex.quote(options.cluster_network)}")
    if config_file:
        parts.append(f"--config {shlex.quote(config_file)}")
    if build.flavor == "ibm" and release_at_least(build.release, IBM_LICENSE_RELEASE):
        parts.append("--automatically-accept-license")
    return " ".join(parts)


def run_bootstrap(
    installer: ClusterNode, options: BootstrapOptions, build: ResolvedBuild
) -> None:
    """Write the bootstrap config file and run ``cephadm bootstrap``."""
    config_file = None
    if options.bootstrap_config:
        config_file = BOOTSTRAP_CONFIG_FILE
        _run(
            installer,
            write_file_command(config_file, "600"),
            "Writing the bootstrap config file",
            stdin=render_ini(options.bootstrap_config),
        )
    cmd = build_bootstrap_command(
        options, build, options.mon_ip_node.ip_address, config_file
    )
    try:
        _run(
            installer,
            cmd,
            "cephadm bootstrap",
            timeout=BOOTSTRAP_TIMEOUT,
            log_output=False,
        )
    finally:
        if config_file:
            installer.exec_command(
                f"rm -f {shlex.quote(config_file)}", check_ec=False, as_root=True
            )


def set_dashboard_password(installer: ClusterNode, options: BootstrapOptions) -> None:
    """Set the dashboard password given with ``-c initial_dashboard_password``.

    ``cephadm bootstrap`` only takes the password on its command line, so the
    bootstrap creates the user with a generated password and this step replaces
    it from a file that only root can read.
    """
    password = options.initial_dashboard_password
    if not password or options.skip_dashboard:
        return
    user = options.initial_dashboard_user or DEFAULT_DASHBOARD_USER
    path = DASHBOARD_PASSWORD_FILE
    try:
        _run(
            installer,
            write_file_command(path, "600"),
            "Writing the dashboard password file",
            log_output=False,
            stdin=password,
        )
        _run(
            installer,
            f"cephadm shell --mount {shlex.quote(path)} -- ceph dashboard "
            f"ac-user-set-password {shlex.quote(user)} "
            f"-i /mnt/{shlex.quote(path.rsplit('/', 1)[1])} --force-password",
            "Setting the dashboard password",
            log_output=False,
        )
    finally:
        installer.exec_command(
            f"rm -f {shlex.quote(path)}", check_ec=False, as_root=True
        )


def distribute_ssh_key(cluster: Cluster, installer: ClusterNode) -> None:
    """Authorize ``/etc/ceph/ceph.pub`` for root on the other nodes."""
    key = _run(installer, f"cat {CEPH_PUB}", "Reading ceph.pub").strip()
    if not _PUBLIC_KEY_RE.match(key):
        raise NodeError("The cephadm public key has an unexpected format.")
    quoted = shlex.quote(key)
    cmd = (
        "umask 077 && mkdir -p /root/.ssh && touch /root/.ssh/authorized_keys && "
        f"{{ grep -qxF {quoted} /root/.ssh/authorized_keys || "
        f"printf '%s\\n' {quoted} >> /root/.ssh/authorized_keys; }}"
    )

    def authorize(node: ClusterNode) -> None:
        _run(node, cmd, "Authorizing the cephadm public key")

    run_on_nodes(
        [node for node in cluster if node is not installer],
        authorize,
        "Cephadm key distribution",
    )


def copy_ceph_files(cluster: Cluster, installer: ClusterNode) -> None:
    """Copy ``ceph.conf``, the admin keyring and ``ceph.pub`` to the other nodes."""
    files = (
        (CEPH_CONF, "644"),
        (ADMIN_KEYRING, "600"),
        (CEPH_PUB, "644"),
    )
    contents = [
        (
            path,
            mode,
            _run(installer, f"cat {path}", f"Reading {path}", log_output=False),
        )
        for path, mode in files
    ]

    def copy(node: ClusterNode) -> None:
        _run(node, f"mkdir -p {CEPH_DIR}", "Creating the Ceph directory")
        for path, mode, content in contents:
            _run(
                node,
                write_file_command(path, mode),
                "Copying the Ceph files",
                log_output=False,
                stdin=content,
            )

    run_on_nodes(
        [node for node in cluster if node is not installer], copy, "Ceph files"
    )


def image_settings(
    images: Mapping[str, str], overrides: Mapping[str, str]
) -> Dict[str, str]:
    """Return ``{service: image}`` for ``container_image_<service>``.

    Manifest names lose the ``_image`` suffix and use ``_`` for ``-``; the
    ``-c <service>_image`` overrides win. Images of :data:`IGNORED_IMAGES` are
    left out.

    Raises:
        ValidationError: On an unusable service name or image reference.
    """
    result: Dict[str, str] = {}
    for source in (images, overrides):
        for name, image in source.items():
            service = name.replace("-", "_").removesuffix("_image")
            if service in IGNORED_IMAGES:
                continue
            if not _SERVICE_NAME_RE.match(service):
                raise ValidationError("An image name contains unsupported characters.")
            result[service] = validate_image(image, f"The image of {service}")
    return result


def public_networks(nodes: Iterable[ClusterNode]) -> List[str]:
    """Return the unique subnets of the nodes, in order."""
    return list(dict.fromkeys(str(node.subnet) for node in nodes if node.subnet))


def apply_ceph_settings(
    installer: ClusterNode,
    cluster: Cluster,
    build: ResolvedBuild,
    options: BootstrapOptions,
) -> None:
    """Set images, public network and the topology settings on the cluster."""
    for service, image in image_settings(build.images, options.image_overrides).items():
        _run(
            installer,
            _ceph_command(
                [
                    "config",
                    "set",
                    "mgr",
                    f"mgr/cephadm/container_image_{service}",
                    image,
                ]
            ),
            f"Setting the {service} image",
        )

    networks = public_networks(cluster)
    if networks:
        _run(
            installer,
            _ceph_command(
                ["config", "set", "global", "public_network", ",".join(networks)]
            ),
            "Setting the public network",
        )
    for setting in options.settings:
        _run(
            installer,
            _ceph_command(["config", "set", setting.who, setting.name, setting.value]),
            f"Setting {setting.name}",
        )
    if build.flavor == "ibm" and release_at_least(build.release, IBM_LICENSE_RELEASE):
        _run(
            installer,
            _ceph_command(["orch", "accept", "call-home-enabled"]),
            "Accepting call home",
        )


def bootstrap_cluster(
    cluster: Cluster,
    build: ResolvedBuild,
    options: BootstrapOptions,
    config: Mapping[str, Any],
) -> None:
    """Bootstrap one cluster (see the module docstring).

    Raises:
        NodeError: When a step fails on a node; the message names the step and
            the node, never a command or a credential.
    """
    installer = options.installer
    log.info(
        "Bootstrapping cluster %s on node %s (%s)",
        cluster.name,
        installer.id,
        installer.vmname,
    )
    setup_repo_and_cephadm(cluster, installer, build)
    login_registries(cluster, build, options, config)
    run_bootstrap(installer, options, build)
    set_dashboard_password(installer, options)
    distribute_ssh_key(cluster, installer)
    copy_ceph_files(cluster, installer)
    apply_ceph_settings(installer, cluster, build, options)
    log.info("Cluster %s bootstrapped", cluster.name)
