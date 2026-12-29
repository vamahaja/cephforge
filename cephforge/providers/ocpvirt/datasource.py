"""Import a QCOW2 or ISO image into OpenShift Virtualization as a DataSource.

:class:`DataSourceImporter` runs the snapshot-backed import of one image:

1. a temporary CDI ``DataVolume`` (HTTP source, ``contentType: kubevirt``)
   imports the image; for Artifactory URLs a temporary ``Secret`` supplies the
   ``Authorization`` header through ``secretExtraHeaders``;
2. a ``VolumeSnapshot`` of the imported PVC is created;
3. a CDI ``DataSource`` references the snapshot;
4. the temporary DataVolume, PVC and Secret are always removed again.

The PVC size is computed from the image (the qcow2 virtual size from its
header, the ISO ``Content-Length``) plus the CDI overhead. The token is never
logged or included in error messages.
"""

import math
import re
import struct
import uuid
from typing import Any, Callable, Dict, Optional, Set
from urllib.parse import urljoin, urlsplit

import requests
from kubernetes import client

from cephforge.core.exceptions import ProviderError, ValidationError
from cephforge.core.logger import get_logger
from cephforge.providers.ocpvirt.api import (
    POLL_INTERVAL,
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
    build_datavolume_spec,
)
from cephforge.providers.ocpvirt.volumes import DATAVOLUME_PLURAL, DataVolumeManager

logger = get_logger("providers.ocpvirt.datasource")

SNAPSHOT_GROUP = "snapshot.storage.k8s.io"
SNAPSHOT_VERSION = "v1"
SNAPSHOT_PLURAL = "volumesnapshots"
DATASOURCE_PLURAL = "datasources"

IMPORT_LABEL = f"{APP_LABEL}/datasource-import"
RUN_LABEL = f"{APP_LABEL}/datasource-import-run"
BIND_IMMEDIATE_ANNOTATION = "cdi.kubevirt.io/storage.bind.immediate.requested"
HEADER_ENTRY_NAME = "header"

SUPPORTED_EXTENSIONS = (".qcow2", ".iso")
# Suffixes appended to the DataSource name: "-import" and "-headers".
MAX_NAME_LENGTH = 54
SNAPSHOT_TIMEOUT = 600

# Default CDI filesystem overhead (6 %), added to the image size.
CDI_OVERHEAD = 0.06
_GIB = 1024**3
_QCOW2_MAGIC = b"QFI\xfb"
_QCOW2_HEADER_SIZE = 32
_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
# (connect, read) timeouts in seconds of the requests to the image host.
HTTP_TIMEOUT = (10, 60)
MAX_REDIRECTS = 5


def validate_datasource_name(name: str) -> str:
    """Return ``name`` when it is a valid, short enough Kubernetes name."""
    if not _NAME_RE.match(name or "") or len(name) > MAX_NAME_LENGTH:
        raise ValidationError(
            "--name must be a lowercase Kubernetes name (letters, digits and "
            f"'-', at most {MAX_NAME_LENGTH} characters)."
        )
    return name


def validate_source_url(url: str) -> str:
    """Return ``url`` when it is a safe ``https`` URL of a QCOW2 or ISO image."""
    text = (url or "").strip()
    message = "--source-url must be an https:// URL without credentials."
    try:
        parts = urlsplit(text)
        hostname = parts.hostname
    except ValueError as exc:
        raise ValidationError(message) from exc
    if (
        parts.scheme != "https"
        or not hostname
        or "@" in parts.netloc
        or re.search(r"\s", text)
    ):
        raise ValidationError(message)
    if image_extension(text) not in SUPPORTED_EXTENSIONS:
        raise ValidationError(
            f"--source-url must point to a {' or '.join(SUPPORTED_EXTENSIONS)} image."
        )
    return text


def image_extension(url: str) -> str:
    """Return the lowercase extension of the URL path (``.qcow2``, ``.iso``)."""
    path = urlsplit(url).path.lower()
    dot = path.rfind(".")
    return path[dot:] if dot != -1 else ""


def is_artifactory_url(url: str) -> bool:
    """Return True when the host of ``url`` is an Artifactory server."""
    return "artifactory" in (urlsplit(url).hostname or "").lower()


def qcow2_virtual_size(header: bytes) -> int:
    """Return the virtual size in bytes from the first 32 bytes of a qcow2 file."""
    if len(header) < _QCOW2_HEADER_SIZE or header[:4] != _QCOW2_MAGIC:
        raise ProviderError("The source image is not a valid QCOW2 file.")
    return int(struct.unpack(">Q", header[24:32])[0])


def padded_size(size_bytes: int) -> str:
    """Return the PVC size (whole Gi) for an image including the CDI overhead."""
    if size_bytes < 1:
        raise ProviderError("The size of the source image is not valid.")
    return f"{max(1, math.ceil(size_bytes * (1 + CDI_OVERHEAD) / _GIB))}Gi"


def _request(
    method: str, url: str, headers: Dict[str, str], **kwargs: Any
) -> requests.Response:
    """Send a request, following redirects only to ``https`` locations.

    Every redirect target is validated before it is requested, the bearer
    header is dropped when the host changes, and an unresolved redirect is an
    error. TLS verification stays enabled.
    """
    for _ in range(MAX_REDIRECTS + 1):
        response = requests.request(
            method,
            url,
            headers=headers,
            allow_redirects=False,
            timeout=HTTP_TIMEOUT,
            **kwargs,
        )
        if not response.is_redirect:
            return response
        target = urljoin(url, response.headers.get("Location", ""))
        response.close()
        parts = urlsplit(target)
        current = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname:
            raise ProviderError("The source URL redirects to a non-https location.")
        if (parts.hostname, parts.port or 443) != (
            current.hostname,
            current.port or 443,
        ):
            headers = {k: v for k, v in headers.items() if k != "Authorization"}
        url = target
    raise ProviderError("The source URL redirects too many times.")


def fetch_image_size(url: str, token: str = "") -> str:
    """Return the PVC size needed for the image at ``url`` (for example ``12Gi``).

    A qcow2 image needs its virtual size, read from the file header with a
    ranged request; for an ISO image the ``Content-Length`` is used. TLS
    verification stays enabled and redirects must stay on ``https``.

    Raises:
        ProviderError: If the image host cannot be read or the size is unusable.
    """
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        if image_extension(url) == ".qcow2":
            header = b""
            response = _request(
                "GET",
                url,
                {**headers, "Range": f"bytes=0-{_QCOW2_HEADER_SIZE - 1}"},
                stream=True,
            )
            try:
                response.raise_for_status()
                for chunk in response.iter_content(chunk_size=_QCOW2_HEADER_SIZE):
                    header += chunk
                    if len(header) >= _QCOW2_HEADER_SIZE:
                        break
            finally:
                response.close()
            return padded_size(qcow2_virtual_size(header))
        response = _request("HEAD", url, headers)
        response.raise_for_status()
        return padded_size(int(response.headers.get("Content-Length", 0)))
    except (requests.RequestException, ValueError) as exc:
        logger.debug("Reading the image size failed", exc_info=True)
        raise ProviderError("Could not read the size of the source image.") from exc


class DataSourceImporter:
    """Import one image and create the snapshot-backed DataSource ``name``."""

    def __init__(
        self,
        api: KubeApi,
        config: OcpVirtConfig,
        name: str,
        source_url: str,
        *,
        artifactory_token: str = "",
        poller: Optional[Poller] = None,
        size_fn: Callable[[str, str], str] = fetch_image_size,
        snapshot_timeout: float = SNAPSHOT_TIMEOUT,
    ) -> None:
        self.api = api
        self.config = config
        self.name = name
        self.source_url = source_url
        self.poller = poller or Poller(POLL_INTERVAL)
        self._size_fn = size_fn
        self._snapshot_timeout = snapshot_timeout
        self.dv_name = f"{name}-import"
        self.secret_name = f"{name}-headers"
        if is_artifactory_url(source_url) and not artifactory_token:
            raise ValidationError(
                "The source is on Artifactory but no artifactory.token is configured."
            )
        self._token = artifactory_token if is_artifactory_url(source_url) else ""
        # A unique marker on every object this run creates. Cleanup only
        # touches objects carrying it, so a create whose outcome is unknown
        # (timeout) is reconciled and a foreign object is never deleted.
        self._run_id = uuid.uuid4().hex
        # Kinds whose create was attempted: "secret", "dv", "snapshot",
        # "datasource".
        self._attempted: Set[str] = set()

    def run(self) -> None:
        """Import the image and create the DataSource.

        Temporary objects are removed afterwards, also on failure or interrupt.

        Raises:
            ProviderError: If an object already exists, an API call fails or
                the VolumeSnapshot does not become ready.
            NodeError: If the DataVolume import fails or times out.
        """
        self._ensure_absent()
        size = self._size_fn(self.source_url, self._token)
        logger.info("Importing %s as DataSource %s (%s)", self._host(), self.name, size)
        try:
            if self._token:
                self._create_secret()
            self._create_datavolume(size)
            DataVolumeManager(self.api, self.config, poller=self.poller).wait_succeeded(
                self.dv_name
            )
            self._create_snapshot()
            self._wait_snapshot_ready()
            self._create_datasource()
        finally:
            self._cleanup()
        logger.info("DataSource %s is ready", self.name)

    def _host(self) -> str:
        return urlsplit(self.source_url).hostname or ""

    def _labels(self) -> Dict[str, str]:
        return {"app": APP_LABEL, IMPORT_LABEL: "true", RUN_LABEL: self._run_id}

    def _ensure_absent(self) -> None:
        """Refuse to run when any object this run creates already exists."""
        namespace = self.config.namespace
        checks = (
            (CDI_GROUP, CDI_VERSION, DATASOURCE_PLURAL, self.name, "DataSource"),
            (
                SNAPSHOT_GROUP,
                SNAPSHOT_VERSION,
                SNAPSHOT_PLURAL,
                self.name,
                "VolumeSnapshot",
            ),
            (CDI_GROUP, CDI_VERSION, DATAVOLUME_PLURAL, self.dv_name, "DataVolume"),
        )
        for group, version, plural, name, kind in checks:
            if self.api.get_object(group, version, plural, name, namespace=namespace):
                raise ProviderError(
                    f"{kind} {name} already exists in namespace {namespace}; "
                    "choose another --name or delete it first."
                )
        if self.api.read_pvc(self.dv_name, namespace):
            raise ProviderError(
                f"PersistentVolumeClaim {self.dv_name} already exists in "
                f"namespace {namespace}; choose another --name or delete it first."
            )
        if self._token and self.api.read_secret(self.secret_name, namespace):
            raise ProviderError(
                f"Secret {self.secret_name} already exists in namespace {namespace}."
            )

    def _create_secret(self) -> None:
        secret = client.V1Secret(
            api_version="v1",
            kind="Secret",
            metadata=client.V1ObjectMeta(
                name=self.secret_name,
                namespace=self.config.namespace,
                labels=self._labels(),
            ),
            type="Opaque",
            string_data={HEADER_ENTRY_NAME: f"Authorization: Bearer {self._token}"},
        )
        self._attempted.add("secret")
        self.api.create_secret(self.config.namespace, secret)

    def _create_datavolume(self, size: str) -> None:
        http: Dict[str, Any] = {"url": self.source_url}
        if self._token:
            http["secretExtraHeaders"] = [self.secret_name]
        template = build_datavolume_spec(
            name=self.dv_name,
            storage_class=self.config.storage_class,
            size=size,
            source={"http": http},
            access_modes=self.config.access_modes,
        )
        spec = dict(template["spec"], contentType="kubevirt")
        logger.info(
            "Creating DataVolume %s in namespace %s",
            self.dv_name,
            self.config.namespace,
        )
        self._attempted.add("dv")
        self.api.create_object(
            CDI_GROUP,
            CDI_VERSION,
            DATAVOLUME_PLURAL,
            self.config.namespace,
            {
                "apiVersion": f"{CDI_GROUP}/{CDI_VERSION}",
                "kind": "DataVolume",
                "metadata": {
                    "name": self.dv_name,
                    "namespace": self.config.namespace,
                    "labels": self._labels(),
                    "annotations": {BIND_IMMEDIATE_ANNOTATION: "true"},
                },
                "spec": spec,
            },
        )

    def _create_snapshot(self) -> None:
        logger.info("Creating VolumeSnapshot %s", self.name)
        self._attempted.add("snapshot")
        self.api.create_object(
            SNAPSHOT_GROUP,
            SNAPSHOT_VERSION,
            SNAPSHOT_PLURAL,
            self.config.namespace,
            {
                "apiVersion": f"{SNAPSHOT_GROUP}/{SNAPSHOT_VERSION}",
                "kind": "VolumeSnapshot",
                "metadata": {
                    "name": self.name,
                    "namespace": self.config.namespace,
                    "labels": self._labels(),
                },
                "spec": {"source": {"persistentVolumeClaimName": self.dv_name}},
            },
        )

    def _wait_snapshot_ready(self) -> None:
        def check(attempt: int) -> bool:
            snapshot = self.api.get_object(
                SNAPSHOT_GROUP,
                SNAPSHOT_VERSION,
                SNAPSHOT_PLURAL,
                self.name,
                namespace=self.config.namespace,
            )
            status = (snapshot or {}).get("status") or {}
            if status.get("readyToUse") is True:
                logger.info("VolumeSnapshot %s is ready", self.name)
                return True
            if status.get("error"):
                raise ProviderError(f"VolumeSnapshot {self.name} failed.")
            if is_log_attempt(attempt):
                logger.info("Waiting for VolumeSnapshot %s to be ready", self.name)
            return False

        if not self.poller.wait(check, self._snapshot_timeout):
            raise ProviderError(
                f"VolumeSnapshot {self.name} not ready within "
                f"{int(self._snapshot_timeout)}s."
            )

    def _create_datasource(self) -> None:
        logger.info("Creating DataSource %s", self.name)
        self._attempted.add("datasource")
        self.api.create_object(
            CDI_GROUP,
            CDI_VERSION,
            DATASOURCE_PLURAL,
            self.config.namespace,
            {
                "apiVersion": f"{CDI_GROUP}/{CDI_VERSION}",
                "kind": "DataSource",
                "metadata": {
                    "name": self.name,
                    "namespace": self.config.namespace,
                    "labels": self._labels(),
                },
                "spec": {
                    "source": {
                        "snapshot": {
                            "name": self.name,
                            "namespace": self.config.namespace,
                        }
                    }
                },
            },
        )

    def _is_marked(self, obj: Optional[Dict[str, Any]]) -> bool:
        labels = ((obj or {}).get("metadata") or {}).get("labels") or {}
        return labels.get(RUN_LABEL) == self._run_id

    def _get_ours(self, group: str, version: str, plural: str, name: str):
        """Return the object when it carries this run's marker, else None.

        An API error is logged and treated as "not ours", so nothing is
        deleted on an unknown state.
        """
        try:
            obj = self.api.get_object(
                group, version, plural, name, namespace=self.config.namespace
            )
        except KubeApiError as exc:
            logger.warning("Looking up %s %s failed (%s)", plural, name, exc)
            return None
        return obj if self._is_marked(obj) else None

    def _secret_is_ours(self) -> bool:
        try:
            secret = self.api.read_secret(self.secret_name, self.config.namespace)
        except KubeApiError as exc:
            logger.warning("Looking up Secret %s failed (%s)", self.secret_name, exc)
            return False
        labels = getattr(getattr(secret, "metadata", None), "labels", None) or {}
        return labels.get(RUN_LABEL) == self._run_id

    def _delete(self, kind: str, name: str, delete: Callable[[], None]) -> None:
        """Best-effort delete; a failure is logged and never raised."""
        try:
            delete()
            logger.info("Deleted %s %s", kind, name)
        except KubeApiError as exc:
            if exc.status != 404:
                logger.warning("Deleting %s %s failed (%s)", kind, name, exc)

    def _delete_owned_pvc(self, dv_uid: Optional[str]) -> None:
        """Delete the imported PVC only when CDI created it for our DataVolume."""
        namespace = self.config.namespace
        try:
            pvc = self.api.read_pvc(self.dv_name, namespace)
        except KubeApiError as exc:
            logger.warning("Looking up PVC %s failed (%s)", self.dv_name, exc)
            return
        if pvc is None:
            return
        owners = getattr(pvc.metadata, "owner_references", None) or []
        if any(
            owner.kind == "DataVolume"
            and owner.name == self.dv_name
            and (not dv_uid or owner.uid == dv_uid)
            for owner in owners
        ):
            self._delete(
                "PersistentVolumeClaim",
                self.dv_name,
                lambda: self.api.delete_pvc(self.dv_name, namespace),
            )
        else:
            logger.warning(
                "PVC %s is not owned by DataVolume %s; leaving it",
                self.dv_name,
                self.dv_name,
            )

    def _cleanup(self) -> None:
        """Remove the temporary objects (and a snapshot without DataSource).

        Only objects carrying this run's marker are deleted. A create that
        failed with an unknown outcome is reconciled by looking the object up.
        """
        namespace = self.config.namespace
        # The snapshot is kept when any DataSource of that name exists (ours or
        # a foreign one created meanwhile) or when that cannot be determined.
        keep_snapshot = False
        if "snapshot" in self._attempted:
            try:
                keep_snapshot = (
                    self.api.get_object(
                        CDI_GROUP,
                        CDI_VERSION,
                        DATASOURCE_PLURAL,
                        self.name,
                        namespace=namespace,
                    )
                    is not None
                )
            except KubeApiError as exc:
                keep_snapshot = True
                logger.warning(
                    "Looking up DataSource %s failed (%s); keeping its snapshot",
                    self.name,
                    exc,
                )
        if "snapshot" in self._attempted and not keep_snapshot:
            if self._get_ours(
                SNAPSHOT_GROUP, SNAPSHOT_VERSION, SNAPSHOT_PLURAL, self.name
            ):
                self._delete(
                    "VolumeSnapshot",
                    self.name,
                    lambda: self.api.delete_object(
                        SNAPSHOT_GROUP,
                        SNAPSHOT_VERSION,
                        SNAPSHOT_PLURAL,
                        namespace,
                        self.name,
                    ),
                )
        if "dv" in self._attempted:
            volume = self._get_ours(
                CDI_GROUP, CDI_VERSION, DATAVOLUME_PLURAL, self.dv_name
            )
            if volume:
                dv_uid = (volume.get("metadata") or {}).get("uid")
                self._delete(
                    "DataVolume",
                    self.dv_name,
                    lambda: self.api.delete_object(
                        CDI_GROUP,
                        CDI_VERSION,
                        DATAVOLUME_PLURAL,
                        namespace,
                        self.dv_name,
                    ),
                )
                self._delete_owned_pvc(dv_uid)
        if "secret" in self._attempted and self._secret_is_ours():
            self._delete(
                "Secret",
                self.secret_name,
                lambda: self.api.delete_secret(self.secret_name, namespace),
            )
