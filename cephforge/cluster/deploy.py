"""Cluster deployer: provision the systems, then bootstrap and validate Ceph.

Flow of :meth:`ClusterDeployer.run`::

    Provisioner (create, connect, prerequisites, cluster-conf)
        -> per cluster: cephadm bootstrap -> validation -> summary

Systems are never deleted, also not when a step fails: they are kept for
debugging and listed in the failure message. Nothing printed contains a
credential; details go to the log file.
"""

import logging
import sys
import time
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple

from cephforge.cluster.bootstrap import bootstrap_cluster
from cephforge.cluster.build import ResolvedBuild
from cephforge.cluster.options import BootstrapOptions, CustomOptions, bootstrap_options
from cephforge.cluster.validate import DEFAULT_DASHBOARD_USER, validate_cluster
from cephforge.core.config import RunInputs
from cephforge.core.logger import LOG_FILE_NAME
from cephforge.core.models import Cluster
from cephforge.providers.prereq import PrereqPlan
from cephforge.providers.provisioner import EXIT_FAILURE, EXIT_OK, Provisioner
from cephforge.providers.runner import (
    close_clusters,
    cluster_entries,
    format_failure_reason,
)

DEFAULT_DASHBOARD_PORT = 8443


class ClusterDeployer:
    """Orchestrates one ``cluster deploy`` run."""

    def __init__(
        self,
        inputs: RunInputs,
        prepared: Any,
        run_dir: Path,
        logger: logging.Logger,
        run_id: str,
        build: ResolvedBuild,
        custom: CustomOptions,
        prereq_plan: Optional[PrereqPlan] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        """Create the deployer.

        Args:
            inputs: Validated command line inputs.
            prepared: :class:`cephforge.core.config.PreparedRun`.
            run_dir: Run directory (log file, VM configuration copies).
            logger: Logger of the run; details go here, never secrets.
            run_id: Run identifier used in the names of the systems.
            build: The resolved Ceph build.
            custom: The validated ``-c`` bootstrap values.
            prereq_plan: Prerequisite plan run by the provisioner.
            sleep_fn: Sleep function of the provisioner (tests).
        """
        self.inputs = inputs
        self.prepared = prepared
        self.run_dir = Path(run_dir)
        self.logger = logger
        self.run_id = run_id
        self.build = build
        self.custom = custom
        self.provisioner = Provisioner(
            inputs,
            prepared,
            self.run_dir,
            logger,
            run_id,
            prereq_plan=prereq_plan,
            sleep_fn=sleep_fn,
            keep_open=True,
        )

    def run(self) -> int:
        """Provision, bootstrap and validate every cluster.

        Returns:
            0 on success, 1 on failure (a message is printed to stderr and the
            systems are kept). ``KeyboardInterrupt`` is re-raised after the
            SSH connections were closed.
        """
        try:
            if self.provisioner.run() != EXIT_OK:
                return EXIT_FAILURE
            deployed = self._deploy()
        except KeyboardInterrupt:
            self._print_kept("Cluster deployment interrupted.")
            raise
        except Exception as exc:
            reason = format_failure_reason(exc)
            self.logger.error("Run failed: %s", reason)
            self.logger.debug("Failure details", exc_info=True)
            self._print_kept(f"Cluster deployment failed: {reason}")
            return EXIT_FAILURE
        finally:
            close_clusters(self.provisioner.clusters, self.logger)
        self._print_summary(deployed)
        return EXIT_OK

    def _deploy(self) -> List[Tuple[Cluster, BootstrapOptions]]:
        """Bootstrap and validate every cluster; return the options used."""
        entries = {
            str(entry.get("name") or "ceph"): entry
            for entry in cluster_entries(self.prepared.topology)
        }
        deployed: List[Tuple[Cluster, BootstrapOptions]] = []
        for cluster in self.provisioner.clusters:
            options = bootstrap_options(cluster, entries[cluster.name], self.custom)
            bootstrap_cluster(cluster, self.build, options, self.prepared.credentials)
            validate_cluster(cluster, options)
            deployed.append((cluster, options))
        return deployed

    def _print_kept(self, headline: str) -> None:
        """Tell the user that the systems were kept (stderr)."""
        print(
            "\n".join(
                [
                    headline,
                    "The systems were NOT deleted; they are kept for debugging "
                    "and must be removed manually "
                    f"(run id {self.run_id}, env {self.inputs.env}).",
                    f"Cluster conf: {self.inputs.output_cluster_conf}",
                    f"Details: {self.run_dir / LOG_FILE_NAME}",
                ]
            ),
            file=sys.stderr,
        )

    def _print_summary(self, deployed: List[Tuple[Cluster, BootstrapOptions]]) -> None:
        """Print the deployed clusters; no password or key is shown."""
        print("\nDeployed clusters:")
        for cluster, options in deployed:
            print(f"  Cluster: {cluster.name}")
            print(f"    Installer     : {options.installer.hostname}")
            if not options.skip_dashboard:
                port = options.ssl_dashboard_port or DEFAULT_DASHBOARD_PORT
                user = options.initial_dashboard_user or DEFAULT_DASHBOARD_USER
                address = options.mon_ip_node.ip_address
                if ":" in address:
                    address = f"[{address}]"
                print(f"    Dashboard     : https://{address}:{port} (user {user})")
        print(f"\nRun id        : {self.run_id}")
        print(f"Cluster conf  : {self.inputs.output_cluster_conf}")
        print(f"Run directory : {self.run_dir}")
