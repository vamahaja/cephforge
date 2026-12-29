"""Checks of a freshly bootstrapped cluster (after ``cephadm bootstrap``).

For one cluster :func:`validate_cluster` checks that

* ``ceph.conf`` and the admin keyring exist on every node and
  ``/var/log/ceph/cephadm.log`` on the installer node;
* ``ceph orch ls`` lists the services that the bootstrap options imply (``mon``,
  ``mgr``, ``crash`` and, unless skipped, the monitoring stack);
* the cluster fsid is the requested one, if any;
* the dashboard is served on the requested port and its initial user exists,
  unless the dashboard is skipped. The check uses the Ceph CLI and does not
  open a TLS connection, so no certificate verification is bypassed and the
  password is not needed.

All failures are reported together in one :class:`NodeError`.
"""

import json
import shlex
import time
from typing import Callable, List, Optional, Sequence
from urllib.parse import urlsplit

from cephforge.cluster.options import BootstrapOptions
from cephforge.core.exceptions import NodeError
from cephforge.core.logger import get_logger
from cephforge.core.models import Cluster, ClusterNode
from cephforge.core.ssh import run_on_nodes

log = get_logger("validate")

CEPHADM_LOG = "/var/log/ceph/cephadm.log"
DEFAULT_DASHBOARD_USER = "admin"
CORE_SERVICES = ("mon", "mgr", "crash")
MONITORING_SERVICES = ("prometheus", "grafana", "node-exporter", "alertmanager")
CHECK_ATTEMPTS = 6
CHECK_INTERVAL = 10
CHECK_TIMEOUT = 120


def expected_services(options: BootstrapOptions) -> List[str]:
    """Return the service types that ``orch ls`` must list after the bootstrap.

    With ``--orphan-initial-daemons`` cephadm applies no service specs, so none
    is expected.
    """
    if options.orphan_initial_daemons:
        return []
    services = list(CORE_SERVICES)
    if not options.skip_monitoring_stack:
        services.extend(MONITORING_SERVICES)
    return services


def missing_services(orch_ls_json: str, expected: Sequence[str]) -> List[str]:
    """Return the ``expected`` service types that ``orch ls`` does not list.

    Raises:
        NodeError: When the output is not the JSON list of ``orch ls``.
    """
    try:
        data = json.loads(orch_ls_json)
    except ValueError:
        data = None
    if not isinstance(data, list):
        raise NodeError("ceph orch ls did not return a JSON list.")
    present = {item.get("service_type") for item in data if isinstance(item, dict)}
    return [service for service in expected if service not in present]


def dashboard_port(mgr_services_json: str) -> Optional[int]:
    """Return the port of the dashboard URL of ``ceph mgr services``, or None."""
    try:
        data = json.loads(mgr_services_json)
        url = data.get("dashboard") if isinstance(data, dict) else None
        port = urlsplit(url).port if isinstance(url, str) else None
    except ValueError:
        return None
    return port


def _ceph(node: ClusterNode, args: Sequence[str]) -> str:
    """Run ``ceph <args>`` in the cephadm shell of the installer; return stdout."""
    cmd = "cephadm shell -- ceph " + " ".join(shlex.quote(arg) for arg in args)
    out, err, status = node.exec_command(
        cmd, timeout=CHECK_TIMEOUT, check_ec=False, as_root=True
    )
    if status != 0:
        log.debug("ceph %s failed: %s", " ".join(args), (err or out).strip()[-500:])
        raise NodeError(f"'ceph {' '.join(args)}' failed (exit status {status}).")
    return out


def _check_files(cluster: Cluster, installer: ClusterNode) -> List[str]:
    """Check the Ceph files on every node; return the problems."""

    def check(node: ClusterNode) -> None:
        files = ["/etc/ceph/ceph.conf", "/etc/ceph/ceph.client.admin.keyring"]
        if node is installer:
            files.append(CEPHADM_LOG)
        cmd = " && ".join(f"test -r {shlex.quote(path)}" for path in files)
        _, _, status = node.exec_command(cmd, check_ec=False, as_root=True)
        if status != 0:
            raise NodeError("a Ceph file is missing or not readable")

    try:
        run_on_nodes(list(cluster), check, "Ceph files check")
    except NodeError as exc:
        return [str(exc)]
    return []


def _retry(
    check: Callable[[], List[str]],
    sleep_fn: Callable[[float], None],
    attempts: int,
    interval: float,
) -> List[str]:
    """Run ``check`` until it reports no problem, at most ``attempts`` times."""
    problems: List[str] = []
    for attempt in range(attempts):
        try:
            problems = check()
        except NodeError as exc:
            problems = [str(exc)]
        if not problems:
            return []
        if attempt + 1 < attempts:
            sleep_fn(interval)
    return problems


def _check_cluster(installer: ClusterNode, options: BootstrapOptions) -> List[str]:
    problems: List[str] = []
    expected = expected_services(options)
    if expected:
        missing = missing_services(
            _ceph(installer, ["orch", "ls", "--format", "json"]), expected
        )
        if missing:
            problems.append(
                "services not listed by ceph orch ls: " + ", ".join(missing)
            )
    if options.fsid:
        fsid = _ceph(installer, ["fsid"]).strip()
        if fsid != options.fsid:
            problems.append("the cluster fsid is not the requested one")
    if not options.skip_dashboard:
        port = dashboard_port(_ceph(installer, ["mgr", "services", "--format", "json"]))
        if port is None:
            problems.append("the dashboard is not served by the mgr")
        elif options.ssl_dashboard_port and port != options.ssl_dashboard_port:
            problems.append("the dashboard is not served on the requested port")
        user = options.initial_dashboard_user or DEFAULT_DASHBOARD_USER
        _ceph(installer, ["dashboard", "ac-user-show", user])
    return problems


def validate_cluster(
    cluster: Cluster,
    options: BootstrapOptions,
    sleep_fn: Callable[[float], None] = time.sleep,
    attempts: int = CHECK_ATTEMPTS,
    interval: float = CHECK_INTERVAL,
) -> None:
    """Validate a bootstrapped cluster.

    Raises:
        NodeError: Listing every failed check; no command output or password.
    """
    installer = options.installer
    problems = _check_files(cluster, installer)
    problems.extend(
        _retry(lambda: _check_cluster(installer, options), sleep_fn, attempts, interval)
    )
    if problems:
        raise NodeError(
            f"Validation of cluster {cluster.name} failed: " + "; ".join(problems)
        )
    log.info("Cluster %s validated", cluster.name)
