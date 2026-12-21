"""Pre-created blank DataVolumes of the ocpvirt provider.

Data disks are created up front as standalone blank DataVolumes (in batches)
and attached to the VirtualMachine by name. :class:`DataVolumeManager` creates
them, waits until they are bound and deletes them again.

Only volumes carrying this tool's ``precreated-volume`` label are adopted or
deleted: a DataVolume with the same name that this run did not create is
reported as an error and left untouched.
"""

from typing import Any, Iterable, Optional

from cephforge.core.exceptions import NodeError
from cephforge.core.logger import get_logger
from cephforge.providers.ocpvirt.api import (
    POLL_INTERVAL,
    POLL_TIMEOUT,
    KubeApi,
    KubeApiError,
    Poller,
    is_log_attempt,
)
from cephforge.providers.ocpvirt.config import OcpVirtConfig
from cephforge.providers.ocpvirt.resources import (
    APP_LABEL,
    CDI_GROUP,
    CDI_VERSION,
    ResourceBuilder,
)

logger = get_logger("providers.ocpvirt.volumes")

DATAVOLUME_PLURAL = "datavolumes"
PRECREATED_LABEL = f"{APP_LABEL}/precreated-volume"


class DataVolumeManager:
    """Create, wait for and delete standalone blank DataVolumes."""

    def __init__(
        self,
        api: KubeApi,
        config: OcpVirtConfig,
        builder: Optional[ResourceBuilder] = None,
        poller: Optional[Poller] = None,
    ) -> None:
        self.api = api
        self.config = config
        self.builder = builder or ResourceBuilder(config)
        self.poller = poller or Poller(POLL_INTERVAL)

    def get(self, name: str) -> Optional[dict]:
        """Return the DataVolume or None when it does not exist."""
        return self.api.get_object(
            CDI_GROUP,
            CDI_VERSION,
            DATAVOLUME_PLURAL,
            name,
            namespace=self.config.namespace,
        )

    @staticmethod
    def _is_ours(volume: dict) -> bool:
        labels = (volume.get("metadata") or {}).get("labels") or {}
        return labels.get(PRECREATED_LABEL) == "true"

    def wait_succeeded(self, name: str, timeout: float = POLL_TIMEOUT) -> None:
        """Wait until the DataVolume reaches phase ``Succeeded``.

        Raises:
            NodeError: If the DataVolume fails or is not ready in time.
        """

        def check(attempt: int) -> bool:
            volume = self.get(name)
            if not volume:
                if is_log_attempt(attempt):
                    logger.info("Waiting for DataVolume %s: not found yet", name)
                return False
            phase = (volume.get("status") or {}).get("phase", "")
            if phase == "Succeeded":
                logger.info("DataVolume %s is ready", name)
                return True
            if phase in ("Failed", "Error"):
                raise NodeError(f"DataVolume {name} failed with phase {phase}")
            if is_log_attempt(attempt):
                logger.info(
                    "Waiting for DataVolume %s: phase=%s", name, phase or "unknown"
                )
            return False

        if not self.poller.wait(check, timeout):
            raise NodeError(f"DataVolume {name} not ready within {int(timeout)}s")

    def ensure_blank(self, name: str, size_gib: Any) -> None:
        """Create the blank DataVolume when missing and wait until it is bound.

        An existing DataVolume is only reused when this tool created it.

        Raises:
            NodeError: On API failures, a foreign DataVolume of that name, or a
                DataVolume that does not become ready.
        """
        try:
            existing = self.get(name)
            if existing is None:
                logger.info(
                    "Creating blank DataVolume %s in namespace %s",
                    name,
                    self.config.namespace,
                )
                self.api.create_object(
                    CDI_GROUP,
                    CDI_VERSION,
                    DATAVOLUME_PLURAL,
                    self.config.namespace,
                    self.builder.blank_datavolume(name, size_gib),
                )
            elif not self._is_ours(existing):
                raise NodeError(
                    f"DataVolume {name} already exists and was not created by "
                    "this tool; refusing to use it."
                )
            else:
                logger.info("DataVolume %s already exists; waiting for it", name)
        except KubeApiError as exc:
            raise NodeError(f"Failed to create DataVolume {name}.") from exc
        self.wait_succeeded(name)

    def delete(self, name: str) -> None:
        """Best-effort delete of one DataVolume this tool pre-created."""
        try:
            existing = self.get(name)
            if existing is None:
                return
            if not self._is_ours(existing):
                logger.debug(
                    "DataVolume %s was not pre-created by this tool; not deleting it",
                    name,
                )
                return
            self.api.delete_object(
                CDI_GROUP,
                CDI_VERSION,
                DATAVOLUME_PLURAL,
                self.config.namespace,
                name,
            )
            logger.info("Deleted DataVolume %s", name)
        except KubeApiError as exc:
            if exc.status != 404:
                logger.warning("Deleting DataVolume %s failed (%s)", name, exc)

    def cleanup(self, names: Optional[Iterable[str]]) -> None:
        """Delete pre-created DataVolumes (best effort)."""
        for name in list(names or []):
            self.delete(name)
