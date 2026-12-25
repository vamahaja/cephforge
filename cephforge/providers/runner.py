"""Shared orchestration helpers for Provisioner, ClusterStatus and ClusterDestroyer."""

import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List

from cephforge.core.exceptions import CephForgeError, ValidationError
from cephforge.core.logger import redact
from cephforge.core.models import Cluster, ClusterNode

HOSTNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$")


def cluster_entries(topology: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return the ``ceph-cluster`` mappings from ``spec.ceph-cluster``.

    Raises:
        ValidationError: When ``spec.ceph-cluster`` is missing/empty or a
            cluster name is duplicated.
    """
    spec = topology.get("spec")
    raw_clusters = spec.get("ceph-cluster") if isinstance(spec, dict) else None
    if not isinstance(raw_clusters, list) or not raw_clusters:
        raise ValidationError(
            "The topology needs a non-empty 'spec.ceph-cluster' list."
        )
    entries = []
    names = set()
    for ceph_cluster in raw_clusters:
        if not isinstance(ceph_cluster, dict):
            raise ValidationError(
                "Each entry in 'spec.ceph-cluster' must be a mapping."
            )
        name = ceph_cluster.get("name", "ceph")
        if name in names:
            raise ValidationError(f"The cluster name {name!r} is used twice.")
        names.add(name)
        entries.append(ceph_cluster)
    return entries


def prepare_output_dir(output_cluster_conf: Path, logger: logging.Logger) -> None:
    """Fail early when the output file directory cannot be created or written."""
    output_dir = Path(output_cluster_conf).parent
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        logger.debug("Cannot create the output directory", exc_info=True)
        raise ValidationError(
            "The directory of --output-cluster-conf cannot be created."
        ) from None
    if not os.access(output_dir, os.W_OK | os.X_OK):
        raise ValidationError("The directory of --output-cluster-conf is not writable.")


def connect_node(node: ClusterNode, logger: logging.Logger) -> None:
    """Connect as cephuser and root and adopt the hostname the node reports."""
    node.connect(root=True)
    out, _, _ = node.exec_command("hostname")
    hostname = (out.strip().splitlines() or [""])[0].strip()
    if HOSTNAME_RE.match(hostname):
        node.hostname = hostname
    else:
        logger.warning(
            "Node %s reported an unusable hostname; keeping %s",
            node.id,
            node.hostname,
        )


def close_clusters(clusters: Iterable[Cluster], logger: logging.Logger) -> None:
    """Close every SSH connection across ``clusters``; never raises."""
    for cluster in clusters:
        for node in cluster:
            try:
                node.close()
            except Exception:
                logger.debug("Closing a connection failed", exc_info=True)


def format_failure_reason(exc: Exception) -> str:
    """Return a safe, redacted failure summary for logs and stderr."""
    if isinstance(exc, CephForgeError):
        return redact(str(exc))
    return f"unexpected error ({type(exc).__name__})"
