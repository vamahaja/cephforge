"""Provisioner: create the systems, connect, capture disks and write the cluster-conf.

Flow of :meth:`Provisioner.run`::

    provider -> validate credentials -> create nodes (per cluster)
             -> wait -> SSH connect (concurrent) -> capture data disks
             -> build + write the cluster-conf -> summary

Systems that were created are never deleted, also not when a later step
fails: they are kept for debugging and listed in the failure message.
"""

import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from cephforge.core.bootstrap import bootstrap_node
from cephforge.core.cluster_conf import ClusterConfBuilder
from cephforge.core.config import RunInputs
from cephforge.core.exceptions import CephForgeError, ValidationError
from cephforge.core.logger import LOG_FILE_NAME, generate_run_id, redact
from cephforge.core.models import Cluster, ClusterNode
from cephforge.core.ssh import run_on_nodes
from cephforge.providers.base import CloudProvider, to_cluster_nodes
from cephforge.providers.factory import get_provider

EXIT_OK = 0
EXIT_FAILURE = 1

_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$")


class Provisioner:
    """Orchestrates one provisioning run."""

    def __init__(
        self,
        inputs: RunInputs,
        prepared: Any,
        run_dir: Path,
        logger: logging.Logger,
        run_id: Optional[str] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        """Create the provisioner.

        Args:
            inputs: Validated command line inputs.
            prepared: :class:`cephforge.core.config.PreparedRun` (validated conf,
                VM configuration and cloud credentials; the conf points at the
                per-cluster VM configuration copies of the run directory).
            run_dir: Run directory (log file, VM configuration copies).
            logger: Logger of the run; details go here, never secrets.
            run_id: Run identifier used in the names of the systems
                (generated when omitted).
            sleep_fn: Sleep function of the post-creation wait (tests).
        """
        self.inputs = inputs
        self.prepared = prepared
        self.run_dir = Path(run_dir)
        self.logger = logger
        self.run_id = run_id or generate_run_id()
        self._sleep = sleep_fn
        self.clusters: List[Cluster] = []
        self._created: List[str] = []
        self._creating = False  # set once a provider may have created systems

    def run(self) -> int:
        """Provision the systems and write the cluster-conf.

        Returns:
            0 on success, 1 on failure (a message is printed to stderr and
            the systems that exist are kept). ``KeyboardInterrupt`` is
            re-raised after the kept systems were reported and the SSH
            connections closed.
        """
        try:
            self._provision()
        except KeyboardInterrupt:
            self.logger.error("Run interrupted")
            self._print_kept("Provisioning interrupted.")
            raise
        except Exception as exc:
            self._report_failure(exc)
            return EXIT_FAILURE
        finally:
            self._close()
        self._print_summary()
        return EXIT_OK

    def _provision(self) -> None:
        entries = self._cluster_entries()
        self._prepare_output_dir()

        provider = get_provider(
            self.inputs.provider, self.prepared.credentials, self.inputs.custom_config
        )
        provider.validate_credentials()

        self._creating = True
        for ceph_cluster in entries:
            self.clusters.append(self._create_cluster(provider, ceph_cluster))
        self.logger.info("Done creating instances")

        wait = int(provider.post_create_wait_seconds)
        if wait > 0:
            self.logger.info("Waiting %ds for the instances to be available", wait)
            self._sleep(wait)

        nodes = [node for cluster in self.clusters for node in cluster]
        run_on_nodes(nodes, self._connect_node, "SSH connect")

        builder = ClusterConfBuilder(self.run_id, self.inputs.provider, self.inputs.env)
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
        """Fail before anything is created when the output file cannot be written."""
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
        paths: List[Path] = [self.inputs.topology, self.inputs.credentials]
        if self.inputs.os_conf:
            paths.append(self.inputs.os_conf)
        for optional in (self.inputs.ssh_private_key, self.inputs.ssh_pub_key):
            if optional:
                paths.append(optional)
        return paths

    def _create_cluster(
        self, provider: CloudProvider, ceph_cluster: Dict[str, Any]
    ) -> Cluster:
        name = ceph_cluster.get("name", "ceph")
        self.logger.info("Creating the systems of cluster %s", name)
        vms = provider.create_nodes(
            ceph_cluster,
            self.prepared.os_conf,
            self.run_id,
            self.inputs.env,
            self.inputs.custom_config,
        )
        for vm in vms.values():
            self._created.append(
                f"{name}: {getattr(vm, 'id', '?')} "
                f"{getattr(vm, 'hostname', '?')} {getattr(vm, 'ip_address', '?')}"
            )

        override = self.inputs.ssh_private_key
        nodes = to_cluster_nodes(
            vms,
            provider.ssh_settings,
            use_ipv6=self.inputs.use_ipv6,
            ssh_private_key_override=str(override) if override else None,
            strict_host_key_checking=self.inputs.strict_host_key_checking,
        )
        return Cluster(name, nodes.values(), use_ipv6=self.inputs.use_ipv6)

    def _connect_node(self, node: ClusterNode) -> None:
        """Connect as cephuser and root and adopt the hostname the node reports.

        Nodes with a bootstrap key (onecloud) authorize the regular key first.
        """
        if node.bootstrap_key_path and node.private_key_path:
            bootstrap_node(node, self.run_dir)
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

    def _print_kept(self, headline: str) -> None:
        """Tell the user which systems were kept (stderr)."""
        lines = [headline]
        if self._created:
            lines.append(
                "Systems that were already created were NOT deleted; they are "
                "kept for debugging and must be removed manually "
                f"(run id {self.run_id}, env "
                f"{self.inputs.env})."
            )
            lines.append("Created systems:")
            lines.extend(f"  {entry}" for entry in self._created)
        elif self._creating:
            lines.append(
                "No systems were reported by the provider. Check the provider for "
                "leftovers (nothing is deleted by this tool; "
                f"run id {self.run_id}, env "
                f"{self.inputs.env})."
            )
        else:
            lines.append("No systems were created.")
        lines.append(f"Details: {self.run_dir / LOG_FILE_NAME}")
        print("\n".join(lines), file=sys.stderr)

    def _report_failure(self, exc: Exception) -> None:
        """Log the details and print a generic message."""
        if isinstance(exc, CephForgeError):
            reason = redact(str(exc))
        else:
            reason = f"unexpected error ({type(exc).__name__})"
        self.logger.error("Run failed: %s", reason)
        self.logger.debug("Failure details", exc_info=True)
        self._print_kept(f"Provisioning failed: {reason}")

    def _print_summary(self) -> None:
        """Print the provisioned systems; no key or credential is shown."""
        print("\nProvisioned systems:")
        for cluster in self.clusters:
            print(f"  Cluster: {cluster.name}")
            for node in cluster:
                roles = ",".join(node.roles.to_list(exclude_pool=True))
                print(
                    f"    {node.id:<8s} {node.hostname:<40s} "
                    f"{str(node.ip_address):<40s} {roles}"
                )
        print(f"\nRun id        : {self.run_id}")
        print(f"Cluster conf  : {self.inputs.output_cluster_conf}")
        print(f"Run directory : {self.run_dir}")
