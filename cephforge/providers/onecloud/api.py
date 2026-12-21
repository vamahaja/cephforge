"""Thin wrapper around the OneCloud REST API.

:class:`OnecloudApi` is the only place that talks to the API. It

* keeps TLS verification on (an optional CA bundle can be configured) and
  bounds every request with a (connect, read) timeout;
* retries idempotent calls (GET, DELETE) on HTTP 429/502/503/504 with a
  bounded backoff; ``POST /clusters`` is never retried;
* sends the API key as bearer token and never logs it;
* converts transport errors and error responses into :class:`OnecloudApiError`,
  so server response bodies never reach user-facing messages; a bounded part
  of the body goes to the debug log only.

The response shapes of the API vary between endpoints, so the ``parse_*`` /
``vm_*`` helpers accept the known wrappers (``data``, ``virtualMachines``, ...)
and field spellings (``vmname``, ``vmName``, ...).

:class:`Waiter` is the small wait helper used by the provider; its sleep and
clock functions are injectable for tests.
"""

import time
from typing import Any, Callable, Dict, List, Optional, Sequence
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from cephforge.core.exceptions import ProviderError
from cephforge.core.logger import get_logger
from cephforge.providers.onecloud.config import OnecloudConfig

logger = get_logger("providers.onecloud.api")

# (connect, read) timeout in seconds of every request.
REQUEST_TIMEOUT = (15, 120)

RETRY_STATUSES = (429, 502, 503, 504)
RETRY_TOTAL = 3
RETRY_BACKOFF = 2
RETRY_METHODS = frozenset({"GET", "DELETE"})

POLL_INTERVAL = 30.0
LOG_BODY_LIMIT = 500

# Names the API may use for the VM name and the address of a VM.
VM_NAME_KEYS = ("vmname", "vmName", "VMName", "name")
CLUSTER_NAME_KEYS = ("cluster_name", "clusterName", "name")
VM_IP_KEYS = ("ipaddr", "ipAddr", "ip_address", "public_ip", "floating_ip")


class OnecloudApiError(ProviderError):
    """A OneCloud API request failed.

    ``status`` is the HTTP status code when the server answered, else None.
    ``image_rejected`` is True when the server refused the image for the
    requested site. The message never includes the server response.
    """

    def __init__(
        self,
        message: str,
        status: Optional[int] = None,
        image_rejected: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.image_rejected = image_rejected


class Waiter:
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


def parse_items(data: Any, keys: Sequence[str] = ("data",)) -> List[Dict[str, Any]]:
    """Return the list of mappings of a list response.

    Accepts a bare list, or a mapping that wraps the list under one of
    ``keys`` (directly or one level deeper under the same key).
    """
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if not isinstance(data, dict):
        return []
    for key in keys:
        value = data.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if isinstance(value, dict):
            inner = parse_items(value, keys)
            if inner:
                return inner
    return []


def vm_name(vm: Dict[str, Any]) -> str:
    """Return the name of a VM ('' when it has none)."""
    for key in VM_NAME_KEYS:
        value = vm.get(key)
        if value and isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def vm_ip(vm: Dict[str, Any]) -> str:
    """Return the IPv4 address of a VM ('' when it has none yet)."""
    network = vm.get("network")
    network = network if isinstance(network, dict) else {}
    for key in VM_IP_KEYS:
        value = network.get(key) or vm.get(key)
        if value and isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def vm_state(vm: Dict[str, Any]) -> str:
    """Return the lower-case state of a VM ('' when unknown)."""
    return str(vm.get("state") or vm.get("status") or "").strip().lower()


def cluster_name_of(cluster: Dict[str, Any]) -> str:
    """Return the name of a OneCloud cluster ('' when it has none)."""
    for key in CLUSTER_NAME_KEYS:
        value = cluster.get(key)
        if value and isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def cluster_id_of(cluster: Dict[str, Any]) -> Optional[int]:
    """Return the numeric id of a OneCloud cluster (None when it has none)."""
    for key in ("clusterid", "clusterID"):
        try:
            if cluster.get(key) is not None:
                return int(cluster[key])
        except (TypeError, ValueError):
            return None
    return None


def vm_id(vm: Dict[str, Any]) -> Optional[int]:
    """Return the numeric id of a VM (None when it has none)."""
    value = vm.get("vmid") if vm.get("vmid") is not None else vm.get("vmID")
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


class OnecloudApi:
    """Authenticated client of the OneCloud API."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        ca_cert_path: str = "",
        session: Optional[requests.Session] = None,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._verify: Any = ca_cert_path or True
        self._session = session or self._build_session(api_key)

    @classmethod
    def from_config(cls, config: OnecloudConfig) -> "OnecloudApi":
        """Create the client of a resolved configuration."""
        return cls(config.base_url, config.api_key, config.ca_cert_path)

    @staticmethod
    def _build_session(api_key: str) -> requests.Session:
        session = requests.Session()
        retry = Retry(
            total=RETRY_TOTAL,
            backoff_factor=RETRY_BACKOFF,
            status_forcelist=RETRY_STATUSES,
            allowed_methods=RETRY_METHODS,
            respect_retry_after_header=True,
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("https://", adapter)
        session.headers.update(
            {
                "Accept": "application/json",
                "Authorization": f"Bearer {api_key}",
            }
        )
        return session

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
        ok: Sequence[int] = (200,),
    ) -> Any:
        """Send a request and return the decoded JSON body (None if empty)."""
        url = f"{self._base}{path}"
        try:
            response = self._session.request(
                method,
                url,
                params=params,
                json=body,
                timeout=REQUEST_TIMEOUT,
                verify=self._verify,
            )
        except requests.RequestException as exc:
            logger.debug("%s %s failed", method, path, exc_info=True)
            raise OnecloudApiError(
                f"{method} {path} failed ({type(exc).__name__})."
            ) from exc

        if response.status_code not in ok:
            text = (response.text or "")[:LOG_BODY_LIMIT]
            logger.debug("%s %s -> %s: %s", method, path, response.status_code, text)
            lowered = text.lower()
            rejected = (
                response.status_code == 400
                and "image" in lowered
                and ("not available" in lowered or "given site" in lowered)
            )
            raise OnecloudApiError(
                f"{method} {path} failed with HTTP {response.status_code}.",
                status=response.status_code,
                image_rejected=rejected,
            )
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise OnecloudApiError(
                f"{method} {path} returned an invalid response."
            ) from exc

    def list_images(
        self, site: str = "", arch: str = "", os_name: str = ""
    ) -> List[Dict[str, Any]]:
        """Return the images (``GET /vm/images``) filtered by site/arch/os."""
        params = {
            key: value
            for key, value in (("site", site), ("arch", arch), ("os", os_name))
            if value
        }
        return parse_items(
            self._request("GET", "/vm/images", params=params or None),
            ("data", "images"),
        )

    def list_projects(self, site: str = "") -> List[Dict[str, Any]]:
        """Return the projects (``GET /projects``) of a site."""
        params = {"site": site} if site else None
        return parse_items(
            self._request("GET", "/projects", params=params), ("data", "projects")
        )

    def list_networks(self, site: str = "") -> Any:
        """Return the raw ``GET /networks`` response of a site."""
        params = {"site": site} if site else None
        return self._request("GET", "/networks", params=params)

    def list_clusters(self) -> List[Dict[str, Any]]:
        """Return the clusters (``GET /clusters``)."""
        return parse_items(self._request("GET", "/clusters"), ("data", "clusters"))

    def create_cluster(self, body: Dict[str, Any]) -> int:
        """Deploy a cluster of VMs (``POST /clusters``); return its id.

        Raises:
            OnecloudApiError: If the request fails or no cluster id is returned.
        """
        result = self._request("POST", "/clusters", body=body, ok=(200, 201))
        cluster_id: Any = None
        if isinstance(result, dict):
            data = result.get("data")
            cluster_id = result.get("clusterid") or (
                data.get("clusterID") if isinstance(data, dict) else None
            )
        try:
            return int(cluster_id)
        except (TypeError, ValueError) as exc:
            raise OnecloudApiError("POST /clusters returned no cluster id.") from exc

    def list_cluster_vms(self, cluster_id: int) -> List[Dict[str, Any]]:
        """Return the VMs of a cluster (``GET /vm?clusterid=``)."""
        data = self._request("GET", "/vm", params={"clusterid": int(cluster_id)})
        return parse_items(data, ("data", "virtualMachines", "vms"))

    def get_vm(self, vmid: int) -> Dict[str, Any]:
        """Return the details of a VM (``GET /vm/{id}``)."""
        data = self._request("GET", f"/vm/{quote(str(int(vmid)), safe='')}")
        if isinstance(data, dict):
            inner = data.get("data", data)
            if isinstance(inner, list):
                inner = inner[0] if inner else {}
            if isinstance(inner, dict):
                return inner
        raise OnecloudApiError(f"GET /vm/{int(vmid)} returned an invalid response.")

    def delete_cluster(self, cluster_id: int) -> bool:
        """Delete a cluster; return False when it does not exist any more."""
        try:
            self._request(
                "DELETE",
                f"/clusters/{quote(str(int(cluster_id)), safe='')}",
                ok=(200, 202, 204),
            )
        except OnecloudApiError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    def delete_vm(self, vmid: int) -> bool:
        """Delete a VM; return False when it does not exist any more."""
        try:
            self._request(
                "DELETE", f"/vm/{quote(str(int(vmid)), safe='')}", ok=(200, 202, 204)
            )
        except OnecloudApiError as exc:
            if exc.status == 404:
                return False
            raise
        return True
