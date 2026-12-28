"""Thin, timeout-bounded wrapper around the Kubernetes client for ocpvirt.

:class:`KubeApi` is the only place that talks to the ``kubernetes`` client
libraries. It keeps TLS verification enabled, adds a request timeout to every
call and converts client exceptions into :class:`KubeApiError` so the HTTP
response body (which may echo request data) never reaches user-facing
messages; details go to the debug log only.

:class:`Poller` is the small wait helper shared by the node and volume
classes; its sleep and clock functions are injectable for tests.
"""

import time
from typing import Any, Callable, Dict, List, Optional, Tuple, cast

from kubernetes import client

from cephforge.core.exceptions import ProviderError
from cephforge.core.logger import get_logger
from cephforge.providers.ocpvirt.config import OcpVirtConfig

logger = get_logger("providers.ocpvirt.api")

# (connect, read) timeouts in seconds applied to every API request.
REQUEST_TIMEOUT: Tuple[int, int] = (10, 120)

POLL_INTERVAL = 10.0
# CSI attach (Trident/NFS) after a CDI clone can exceed 20 minutes.
POLL_TIMEOUT = 3600
IP_POLL_TIMEOUT = 600


class KubeApiError(ProviderError):
    """A Kubernetes API request failed.

    ``status`` is the HTTP status code when the server answered, else None.
    The message never includes the server response.
    """

    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


class Poller:
    """Poll a condition until it holds or a timeout expires."""

    def __init__(
        self,
        interval: float = POLL_INTERVAL,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.interval = interval
        self._sleep = sleep_fn
        self._clock = clock

    def wait(self, check: Callable[[int], Any], timeout: float) -> bool:
        """Call ``check(attempt)`` until it returns a truthy value.

        Returns:
            True when the condition was met, False when ``timeout`` expired.
            ``check`` always runs at least once.
        """
        deadline = self._clock() + timeout
        attempt = 0
        while True:
            attempt += 1
            if check(attempt):
                return True
            if self._clock() >= deadline:
                return False
            self._sleep(self.interval)


def is_log_attempt(attempt: int) -> bool:
    """Log the first poll attempt and then every sixth one."""
    return attempt == 1 or attempt % 6 == 0


class KubeApi:
    """Operations on the custom (KubeVirt/CDI) and core API of a namespace."""

    def __init__(self, custom_api: Any, core_api: Any) -> None:
        self.custom_api = custom_api
        self.core_api = core_api

    @classmethod
    def from_config(cls, config: OcpVirtConfig) -> "KubeApi":
        """Create the API clients (bearer token auth, TLS verification on)."""
        configuration = client.Configuration()
        configuration.host = config.server
        configuration.api_key["authorization"] = config.token
        configuration.api_key_prefix["authorization"] = "Bearer"
        configuration.verify_ssl = True
        if config.ssl_ca_cert:
            configuration.ssl_ca_cert = config.ssl_ca_cert
        elif config.ca_cert_data:
            configuration.ca_cert_data = config.ca_cert_data
        api_client = client.ApiClient(configuration)
        return cls(client.CustomObjectsApi(api_client), client.CoreV1Api(api_client))

    @staticmethod
    def _error(operation: str, exc: Exception) -> KubeApiError:
        status = getattr(exc, "status", None)
        status = status if isinstance(status, int) else None
        logger.debug("Kubernetes API call %s failed", operation, exc_info=True)
        suffix = f" (HTTP {status})" if status else ""
        return KubeApiError(
            f"Kubernetes API request failed: {operation}{suffix}", status
        )

    def _call(self, operation: str, fn: Callable[..., Any], *args: Any, **kwargs: Any):
        try:
            return fn(*args, _request_timeout=REQUEST_TIMEOUT, **kwargs)
        except Exception as exc:
            raise self._error(operation, exc) from exc

    def get_object(
        self,
        group: str,
        version: str,
        plural: str,
        name: str,
        namespace: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Return a (namespaced or cluster) custom object, None on HTTP 404."""
        operation = f"get {plural}"
        try:
            if namespace is None:
                return cast(
                    Optional[Dict[str, Any]],
                    self._call(
                        operation,
                        self.custom_api.get_cluster_custom_object,
                        group=group,
                        version=version,
                        plural=plural,
                        name=name,
                    ),
                )
            return cast(
                Optional[Dict[str, Any]],
                self._call(
                    operation,
                    self.custom_api.get_namespaced_custom_object,
                    group=group,
                    version=version,
                    namespace=namespace,
                    plural=plural,
                    name=name,
                ),
            )
        except KubeApiError as exc:
            if exc.status == 404:
                return None
            raise

    def list_objects(
        self,
        group: str,
        version: str,
        plural: str,
        namespace: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return the items of a (namespaced or cluster) custom object list."""
        operation = f"list {plural}"
        if namespace is None:
            response = self._call(
                operation,
                self.custom_api.list_cluster_custom_object,
                group=group,
                version=version,
                plural=plural,
            )
        else:
            response = self._call(
                operation,
                self.custom_api.list_namespaced_custom_object,
                group=group,
                version=version,
                namespace=namespace,
                plural=plural,
            )
        return list((response or {}).get("items") or [])

    def create_object(
        self,
        group: str,
        version: str,
        plural: str,
        namespace: str,
        body: Dict[str, Any],
    ) -> None:
        """Create a namespaced custom object."""
        self._call(
            f"create {plural}",
            self.custom_api.create_namespaced_custom_object,
            group=group,
            version=version,
            namespace=namespace,
            plural=plural,
            body=body,
        )

    def delete_object(
        self, group: str, version: str, plural: str, namespace: str, name: str
    ) -> None:
        """Delete a namespaced custom object (raises KubeApiError, 404 too)."""
        self._call(
            f"delete {plural}",
            self.custom_api.delete_namespaced_custom_object,
            group=group,
            version=version,
            namespace=namespace,
            plural=plural,
            name=name,
            body={},
        )

    def patch_object(
        self,
        group: str,
        version: str,
        plural: str,
        namespace: str,
        name: str,
        body: Dict[str, Any],
    ) -> None:
        """Patch a namespaced custom object."""
        self._call(
            f"patch {plural}",
            self.custom_api.patch_namespaced_custom_object,
            group=group,
            version=version,
            namespace=namespace,
            plural=plural,
            name=name,
            body=body,
        )

    def create_secret(self, namespace: str, body: Any) -> None:
        """Create a Secret."""
        self._call(
            "create secret", self.core_api.create_namespaced_secret, namespace, body
        )

    def read_secret(self, name: str, namespace: str) -> Optional[Any]:
        """Return a Secret, None on HTTP 404."""
        try:
            return self._call(
                "read secret", self.core_api.read_namespaced_secret, name, namespace
            )
        except KubeApiError as exc:
            if exc.status == 404:
                return None
            raise

    def replace_secret(self, name: str, namespace: str, body: Any) -> None:
        """Replace a Secret."""
        self._call(
            "replace secret",
            self.core_api.replace_namespaced_secret,
            name,
            namespace,
            body,
        )

    def delete_secret(self, name: str, namespace: str) -> None:
        """Delete a Secret (raises KubeApiError, 404 too)."""
        self._call(
            "delete secret", self.core_api.delete_namespaced_secret, name, namespace
        )

    def read_pvc(self, name: str, namespace: str) -> Optional[Any]:
        """Return a PersistentVolumeClaim, None on HTTP 404."""
        try:
            return self._call(
                "read persistentvolumeclaim",
                self.core_api.read_namespaced_persistent_volume_claim,
                name,
                namespace,
            )
        except KubeApiError as exc:
            if exc.status == 404:
                return None
            raise

    def delete_pvc(self, name: str, namespace: str) -> None:
        """Delete a PersistentVolumeClaim (raises KubeApiError, 404 too)."""
        self._call(
            "delete persistentvolumeclaim",
            self.core_api.delete_namespaced_persistent_volume_claim,
            name,
            namespace,
        )

    def list_limit_ranges(self, namespace: str) -> List[Any]:
        """Return the LimitRange objects of a namespace."""
        response = self._call(
            "list limitranges", self.core_api.list_namespaced_limit_range, namespace
        )
        return list(getattr(response, "items", None) or [])

    def list_resource_quotas(self, namespace: str) -> List[Any]:
        """Return the ResourceQuota objects of a namespace."""
        response = self._call(
            "list resourcequotas",
            self.core_api.list_namespaced_resource_quota,
            namespace,
        )
        return list(getattr(response, "items", None) or [])
