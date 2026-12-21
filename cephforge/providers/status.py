"""ClusterStatus: collect the details of existing systems and write the cluster-conf.

Flow of :meth:`ClusterStatus.run`::

    provider -> validate credentials -> discover the systems (per cluster)
             -> SSH connect (concurrent) -> capture data disks
             -> build + write the cluster-conf -> summary

Nothing is created, changed or deleted: the systems of a previous
``provision up`` are found by name, so the same ``--topology``, ``--provider``,
``--env`` and ``-c`` options as for ``provision up`` select them.
"""

import logging
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from cephforge.core.cluster_conf import ClusterConfBuilder
from cephforge.core.config import RunInputs
from cephforge.core.exceptions import CephForgeError, ValidationError
from cephforge.core.logger import LOG_FILE_NAME, generate_run_id, redact
from cephforge.core.models import Cluster, ClusterNode
from cephforge.core.ssh import run_on_nodes
from cephforge.providers.base import to_cluster_nodes
from cephforge.providers.factory import get_provider

EXIT_OK = 0
EXIT_FAILURE = 1

# The users of the nodes once ``provision up`` has authorized the regular key
# (OneCloud nodes are first reached with a bootstrap key, only by ``up``).
CEPH_USER = "cephuser"
ROOT_USER = "root"

_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$")


class ClusterStatus:
    """Orchestrates one status run."""

    def __init__(
        self,
        inputs: RunInputs,
        prepared: Any,
        run_dir: Path,
        logger: logging.Logger,
        run_id: Optional[str] = None,
    ) -> None:
        """Create the status collector.

        Args:
            inputs: Validated command line inputs (``inputs.run_id`` selects
                the systems of one ``provision up`` run).
            prepared: :class:`cephforge.core.config.PreparedRun` (topology
                and credentials).
            run_dir: Run directory (log file).
            logger: Logger of the run; details go here, never secrets.
            run_id: Identifier of this run (generated when omitted); not the
                run id of the systems.
        """
        self.inputs = inputs
        self.prepared = prepared
        self.run_dir = Path(run_dir)
        self.logger = logger
        self.run_id = run_id or generate_run_id()
        self.found_run_id: Optional[str] = inputs.run_id
        self.clusters: List[Cluster] = []

    def run(self) -> int:
        """Collect the status and write the cluster-conf.

        Returns:
            0 on success, 1 on failure (a message is printed to stderr).
            ``KeyboardInterrupt`` is re-raised after the SSH connections were
            closed.
        """
        try:
            self._collect()
        except KeyboardInterrupt:
            self.logger.error("Run interrupted")
            print(
                f"Status interrupted. See {self.run_dir / LOG_FILE_NAME}",
                file=sys.stderr,
            )
            raise
        except Exception as exc:
            self._report_failure(exc)
            return EXIT_FAILURE
        finally:
            self._close()
        self._print_summary()
        return EXIT_OK

    def _collect(self) -> None:
        entries = self._cluster_entries()
        self._prepare_output_dir()

        provider = get_provider(
            self.inputs.provider, self.prepared.credentials, self.inputs.custom_config
        )
        provider.validate_credentials()

        for ceph_cluster in entries:
            name = ceph_cluster.get("name", "ceph")
            self.logger.info("Looking for the systems of cluster %s", name)
            # The clusters of a multisite run share the run id of the first one.
            self.found_run_id, vms = provider.discover_nodes(
                ceph_cluster,
                self.inputs.env,
                self.inputs.custom_config,
                self.found_run_id,
            )
            override = self.inputs.ssh_private_key
            nodes = to_cluster_nodes(
                vms,
                provider.ssh_settings,
                use_ipv6=self.inputs.use_ipv6,
                ssh_private_key_override=str(override) if override else None,
                strict_host_key_checking=self.inputs.strict_host_key_checking,
            )
            for node in nodes.values():
                if node.bootstrap_key_path:
                    node.username = CEPH_USER
                    node.root_username = ROOT_USER
            self.clusters.append(
                Cluster(name, nodes.values(), use_ipv6=self.inputs.use_ipv6)
            )

        all_nodes = [node for cluster in self.clusters for node in cluster]
        run_on_nodes(all_nodes, self._connect_node, "SSH connect")

        builder = ClusterConfBuilder(
            str(self.found_run_id), self.inputs.provider, self.inputs.env
        )
        conf = builder.build(self.clusters)
        builder.write(conf, self.inputs.output_cluster_conf, self._protected_paths())

    def _cluster_entries(self) -> List[Dict[str, Any]]:
        """Return the ``ceph-cluster`` mappings; names must be unique."""
        entries = []
        names = set()
        for item in self.prepared.topology.get("globals") or []:
            ceph_cluster = item["ceph-cluster"]
            name = ceph_cluster.get("name", "ceph")
            if name in names:
                raise ValidationError(f"The cluster name {name!r} is used twice.")
            names.add(name)
            entries.append(ceph_cluster)
        return entries

    def _prepare_output_dir(self) -> None:
        """Fail early when the output file cannot be written."""
        assert self.inputs.output_cluster_conf is not None  # noqa: S101
        output_dir = Path(self.inputs.output_cluster_conf).parent
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            self.logger.debug("Cannot create the output directory", exc_info=True)
            raise ValidationError(
                "The directory of --output-cluster-conf cannot be created."
            ) from None
        if not os.access(output_dir, os.W_OK | os.X_OK):
            raise ValidationError(
                "The directory of --output-cluster-conf is not writable."
            )

    def _protected_paths(self) -> List[Path]:
        """Input files that the cluster-conf must never overwrite."""
        paths = [self.inputs.topology, self.inputs.credentials]
        if self.inputs.ssh_private_key:
            paths.append(self.inputs.ssh_private_key)
        return paths

    def _connect_node(self, node: ClusterNode) -> None:
        """Connect as cephuser and root and adopt the hostname the node reports."""
        node.connect(root=True)
        out, _, _ = node.exec_command("hostname")
        hostname = (out.strip().splitlines() or [""])[0].strip()
        if _HOSTNAME_RE.match(hostname):
            node.hostname = hostname
        else:
            self.logger.warning(
                "Node %s reported an unusable hostname; keeping %s",
                node.id,
                node.hostname,
            )

    def _close(self) -> None:
        """Close every SSH connection; never raises."""
        for cluster in self.clusters:
            for node in cluster:
                try:
                    node.close()
                except Exception:
                    self.logger.debug("Closing a connection failed", exc_info=True)

    def _report_failure(self, exc: Exception) -> None:
        """Log the details and print a generic message."""
        if isinstance(exc, CephForgeError):
            reason = redact(str(exc))
        else:
            reason = f"unexpected error ({type(exc).__name__})"
        self.logger.error("Run failed: %s", reason)
        self.logger.debug("Failure details", exc_info=True)
        print(
            f"Status failed: {reason}\nDetails: {self.run_dir / LOG_FILE_NAME}",
            file=sys.stderr,
        )

    def _print_summary(self) -> None:
        """Print the systems; no key or credential is shown."""
        print(f"\nSystems of run {self.found_run_id}:")
        for cluster in self.clusters:
            print(f"  Cluster: {cluster.name}")
            for node in cluster:
                roles = ",".join(node.roles.to_list(exclude_pool=True))
                print(
                    f"    {node.id:<8s} {node.hostname:<40s} "
                    f"{str(node.ip_address):<40s} {roles}"
                )
        print(f"\nCluster conf  : {self.inputs.output_cluster_conf}")
        print(f"Run directory : {self.run_dir}")
