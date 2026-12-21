"""ClusterDestroyer: destroy the systems and cloud resources of a cluster topology.

Flow of :meth:`ClusterDestroyer.run`::

    provider -> validate credentials -> destroy nodes (per cluster) -> summary
"""

import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from cephforge.core.config import RunInputs
from cephforge.core.logger import LOG_FILE_NAME, generate_run_id
from cephforge.providers.base import DestroyResult
from cephforge.providers.factory import get_provider
from cephforge.providers.runner import cluster_entries, format_failure_reason

EXIT_OK = 0
EXIT_FAILURE = 1


class ClusterDestroyer:
    """Orchestrates one cluster destruction run."""

    def __init__(
        self,
        inputs: RunInputs,
        prepared: Any,
        run_dir: Path,
        logger: logging.Logger,
        run_id: Optional[str] = None,
        dry_run: bool = False,
    ) -> None:
        """Create the destroyer.

        Args:
            inputs: Validated command line inputs.
            prepared: Loaded configuration (topology, credentials).
            run_dir: Run directory for logging.
            logger: Logger of the run.
            run_id: Unique run identifier.
            dry_run: Whether to preview resources instead of deleting.
        """
        self.inputs = inputs
        self.prepared = prepared
        self.run_dir = Path(run_dir)
        self.logger = logger
        self.run_id = run_id or generate_run_id()
        self.dry_run = dry_run
        self.results: Dict[str, DestroyResult] = {}

    def run(self) -> int:
        """Destroy or preview destruction of cluster resources.

        Returns:
            0 on success, 1 on failure.
        """
        try:
            self._destroy()
        except KeyboardInterrupt:
            self.logger.error("Run interrupted")
            print(
                f"Destruction interrupted. See {self.run_dir / LOG_FILE_NAME}",
                file=sys.stderr,
            )
            raise
        except Exception as exc:
            self._report_failure(exc)
            return EXIT_FAILURE
        self._print_summary()
        return EXIT_OK

    def _destroy(self) -> None:
        entries = self._cluster_entries()

        provider = get_provider(
            self.inputs.provider, self.prepared.credentials, self.inputs.custom_config
        )
        provider.validate_credentials()

        for ceph_cluster in entries:
            name = ceph_cluster.get("name", "ceph")
            self.logger.info(
                "%s the systems of cluster %s",
                "Previewing destruction of" if self.dry_run else "Destroying",
                name,
            )
            result = provider.destroy_nodes(
                ceph_cluster,
                self.inputs.env,
                self.inputs.custom_config,
                dry_run=self.dry_run,
            )
            self.results[name] = result
        self.logger.info(
            "Done %s instances",
            "previewing" if self.dry_run else "destroying",
        )

    def _cluster_entries(self) -> List[Dict[str, Any]]:
        """Return the ``ceph-cluster`` mappings; names must be unique."""
        return cluster_entries(self.prepared.topology, allow_unwrapped=True)

    def _report_failure(self, exc: Exception) -> None:
        """Log the details and print a message."""
        reason = format_failure_reason(exc)
        self.logger.error("Run failed: %s", reason)
        self.logger.debug("Failure details", exc_info=True)
        print(
            f"Destruction failed: {reason}\nDetails: {self.run_dir / LOG_FILE_NAME}",
            file=sys.stderr,
        )

    def _print_summary(self) -> None:
        """Print the summary of destroyed or previewed resources."""
        header = (
            "\nDry run - matching resources to destroy:"
            if self.dry_run
            else "\nDestroyed resources:"
        )
        print(header)
        for cluster_name, result in self.results.items():
            print(f"  Cluster: {cluster_name}")
            total_items = (
                len(result.vms)
                + len(result.volumes)
                + len(result.dns_records)
                + len(result.secrets)
            )
            if total_items == 0:
                print("    No matching resources found.")
                continue

            if result.vms:
                print("    VMs / Instances:")
                for vm in result.vms:
                    print(f"      {vm}")
            if result.volumes:
                print("    Volumes:")
                for vol in result.volumes:
                    print(f"      {vol}")
            if result.dns_records:
                print("    DNS records:")
                for rec in result.dns_records:
                    print(f"      {rec}")
            if result.secrets:
                print("    Secrets:")
                for sec in result.secrets:
                    print(f"      {sec}")
        print(f"\nRun directory : {self.run_dir}")


__all__ = ("ClusterDestroyer", "EXIT_OK", "EXIT_FAILURE")
