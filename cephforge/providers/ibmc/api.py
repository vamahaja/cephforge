"""Thin wrapper around the IBM Cloud VPC and DNS Services SDK clients.

:class:`IbmcApi` is the only place that talks to the IBM SDKs. It

* shares one authenticated client per (service, API key, URL) in the process:
  a fleet run reuses keep-alive connections and the IAM token instead of
  opening a TLS handshake per node;
* keeps TLS verification on (the SDK adapter enforces TLS 1.2+) and bounds
  every request with a (connect, read) timeout;
* absorbs HTTP 429 responses with a bounded backoff (:func:`retry_on_rate_limit`);
* converts SDK/transport exceptions into :class:`IbmcApiError`, so server
  response bodies never reach user-facing messages; details go to the debug
  log only.

:class:`Waiter` is the small wait helper used by the node class; its sleep and
clock functions are injectable for tests.
"""

import hashlib
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple, cast
from urllib.parse import parse_qs, urlsplit

from ibm_cloud_networking_services import DnsSvcsV1
from ibm_cloud_sdk_core.api_exception import ApiException
from ibm_cloud_sdk_core.authenticators import IAMAuthenticator
from ibm_cloud_sdk_core.http_adapter import SSLHTTPAdapter
from ibm_vpc import VpcV1
from requests.exceptions import RequestException

from cephforge.core.exceptions import ProviderError, ValidationError
from cephforge.core.logger import get_logger
from cephforge.providers.ibmc.config import DEFAULT_DNS_SERVICE_URL, IbmcConfig

logger = get_logger("providers.ibmc.api")

# HTTP status IBM Cloud returns when the API rate limit is hit, the number of
# blind (backoff) attempts a rate-limited call gets, and the maximum total time
# one call may spend honouring server-requested cooldowns (Retry-After).
RATE_LIMIT_STATUS = 429
RATE_LIMIT_TRIES = 5
RATE_LIMIT_MAX_WAIT = 600
_INITIAL_BACKOFF = 5
_MAX_BACKOFF = 60

# (connect, read) timeout of every request. A stalled TLS handshake fails fast
# so the retry layers can recover within seconds.
CONNECT_TIMEOUT = 15
READ_TIMEOUT = 130

# The default requests pool holds 10 connections; size it for the provisioning
# worker concurrency so pooled connections are not discarded.
POOL_SIZE = 64

# Page size and upper bound of pages read from paginated list calls.
PAGE_LIMIT = 100
MAX_PAGES = 100

DNS_USER_AGENT = "ibmcloud-dns-sdk/1.0 (safe-fetch-script)"

POLL_INTERVAL = 5.0


class IbmcApiError(ProviderError):
    """An IBM Cloud API request failed.

    ``status`` is the HTTP status code when the server answered, else None.
    The message never includes the server response.
    """

    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


class IbmcResourceNotFound(ValidationError):
    """A named IBM Cloud resource (VPC, subnet, image, ...) does not exist.

    It is a configuration problem (a name of the credentials, platform file,
    VM configuration or cluster conf), so it is never retried.
    """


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


def _retry_after(exc: ApiException) -> Optional[int]:
    """Return the positive ``Retry-After`` seconds of a response, else None."""
    headers = getattr(getattr(exc, "http_response", None), "headers", None)
    if not headers:
        return None
    try:
        seconds = int(headers.get("Retry-After"))
    except (TypeError, ValueError):
        return None
    # A non-positive value (retry now) is treated as absent so that it cannot
    # bypass the attempt budget.
    return seconds if seconds > 0 else None


def retry_on_rate_limit(
    fn: Callable[..., Any],
    *args: Any,
    sleep_fn: Callable[[float], None] = time.sleep,
    **kwargs: Any,
) -> Any:
    """Invoke an SDK call, backing off while the API rate limit is hit.

    IBM Cloud signals rate limiting with HTTP 429 and may ask for a cooldown
    via ``Retry-After``. A cooldown is honoured in full (at most
    :data:`RATE_LIMIT_MAX_WAIT` seconds in total per call) and does not use up
    an attempt; otherwise the call is retried with an exponential backoff for
    at most :data:`RATE_LIMIT_TRIES` attempts.

    Raises:
        ApiException: When the call fails with a non-rate-limit error or stays
            rate limited after the retries.
    """
    backoff = _INITIAL_BACKOFF
    attempt = 0
    cooldown_spent = 0
    while True:
        try:
            return fn(*args, **kwargs)
        except ApiException as exc:
            if exc.status_code != RATE_LIMIT_STATUS:
                raise
            retry_after = _retry_after(exc)
            if retry_after and cooldown_spent < RATE_LIMIT_MAX_WAIT:
                delay = min(retry_after, RATE_LIMIT_MAX_WAIT - cooldown_spent)
                cooldown_spent += delay
            else:
                attempt += 1
                if attempt >= RATE_LIMIT_TRIES:
                    raise
                delay = backoff
                backoff = min(backoff * 2, _MAX_BACKOFF)
            logger.warning(
                "Rate limited on %s (attempt %d), retrying in %ss",
                getattr(fn, "__name__", "API call"),
                attempt,
                delay,
            )
            sleep_fn(delay)


# Keyed by (kind, sha256 of the API key, URL) so the key itself is not kept as
# a dictionary key.
_CLIENTS: Dict[Tuple[str, str, str], Any] = {}
_CLIENTS_LOCK = threading.Lock()


def clear_shared_clients() -> None:
    """Forget the cached service clients (used by tests)."""
    with _CLIENTS_LOCK:
        _CLIENTS.clear()


def _shared_client(
    kind: str, access_key: str, url: str, factory: Callable[[], Any]
) -> Any:
    """Return the cached client, building it once via ``factory``.

    Building performs no network call (the IAM token is fetched lazily), so
    holding the lock while building is cheap.
    """
    digest = hashlib.sha256(access_key.encode("utf-8")).hexdigest()
    key = (kind, digest, url)
    with _CLIENTS_LOCK:
        if key not in _CLIENTS:
            _CLIENTS[key] = factory()
        return _CLIENTS[key]


def _enlarge_connection_pool(service: Any) -> None:
    """Mount an adapter sized for the provisioning concurrency (TLS 1.2+)."""
    adapter = SSLHTTPAdapter(pool_connections=POOL_SIZE, pool_maxsize=POOL_SIZE)
    service.http_client.mount("https://", adapter)


def get_vpc_service(access_key: str, service_url: str) -> Any:
    """Return the shared authenticated VPC client of ``service_url``."""

    def build() -> Any:
        service = VpcV1(authenticator=IAMAuthenticator(access_key))
        service.set_service_url(service_url=service_url)
        service.set_http_config({"timeout": (CONNECT_TIMEOUT, READ_TIMEOUT)})
        _enlarge_connection_pool(service)
        return service

    return _shared_client("vpc", access_key, service_url, build)


def get_dns_service(access_key: str, service_url: str = DEFAULT_DNS_SERVICE_URL) -> Any:
    """Return the shared authenticated DNS Services client of ``service_url``."""

    def build() -> Any:
        service = DnsSvcsV1(authenticator=IAMAuthenticator(access_key))
        service.set_service_url(service_url=service_url)
        service.set_default_headers(
            {"User-Agent": DNS_USER_AGENT, "Accept": "application/json"}
        )
        service.set_http_config({"timeout": (CONNECT_TIMEOUT, READ_TIMEOUT)})
        _enlarge_connection_pool(service)
        return service

    return _shared_client("dns", access_key, service_url, build)


class IbmcApi:
    """The IBM Cloud VPC and DNS Services operations used by the provider."""

    def __init__(
        self,
        vpc: Any,
        dns: Any,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._vpc = vpc
        self._dns = dns
        self._sleep = sleep_fn

    @classmethod
    def from_config(
        cls, config: IbmcConfig, sleep_fn: Callable[[float], None] = time.sleep
    ) -> "IbmcApi":
        """Create the API from the (shared) SDK clients of ``config``."""
        return cls(
            get_vpc_service(config.access_key, config.service_url),
            get_dns_service(config.access_key, config.dns_service_url),
            sleep_fn,
        )

    @staticmethod
    def _error(operation: str, exc: Exception, status: Optional[int]) -> IbmcApiError:
        logger.debug("IBM Cloud API call %s failed", operation, exc_info=True)
        suffix = f" (HTTP {status})" if status else ""
        return IbmcApiError(
            f"IBM Cloud API request failed: {operation}{suffix}", status
        )

    def _call(self, operation: str, fn: Callable[..., Any], *args: Any, **kwargs: Any):
        """Run an SDK call with rate-limit backoff; return the SDK response."""
        try:
            return retry_on_rate_limit(fn, *args, sleep_fn=self._sleep, **kwargs)
        except ApiException as exc:
            raise self._error(operation, exc, exc.status_code) from exc
        except RequestException as exc:
            raise self._error(operation, exc, None) from exc

    def _result(self, operation: str, fn: Callable[..., Any], *args, **kwargs) -> Any:
        return self._call(operation, fn, *args, **kwargs).get_result()

    def _list_all(
        self, operation: str, fn: Callable[..., Any], key: str, **kwargs: Any
    ) -> List[Dict[str, Any]]:
        """Return all items of a paginated VPC list call (follows ``next``)."""
        items: List[Dict[str, Any]] = []
        start: Optional[str] = None
        for _ in range(MAX_PAGES):
            params = dict(kwargs, limit=PAGE_LIMIT)
            if start:
                params["start"] = start
            result = self._result(operation, fn, **params) or {}
            items.extend(result.get(key) or [])
            href = (result.get("next") or {}).get("href")
            starts = parse_qs(urlsplit(href).query).get("start") if href else None
            start = starts[0] if starts else None
            if not start:
                break
        return items

    def list_vpcs(self) -> List[Dict[str, Any]]:
        """Return the VPCs of the region."""
        return self._list_all("list vpcs", self._vpc.list_vpcs, "vpcs")

    def list_subnets(self, vpc_id: str) -> List[Dict[str, Any]]:
        """Return the subnets of a VPC."""
        return self._list_all(
            "list subnets", self._vpc.list_subnets, "subnets", vpc_id=vpc_id
        )

    def list_security_groups(self, vpc_id: str) -> List[Dict[str, Any]]:
        """Return the security groups of a VPC."""
        return self._list_all(
            "list security groups",
            self._vpc.list_security_groups,
            "security_groups",
            vpc_id=vpc_id,
        )

    def list_images(self, name: str) -> List[Dict[str, Any]]:
        """Return the images called ``name``."""
        return self._list_all("list images", self._vpc.list_images, "images", name=name)

    def list_keys(self) -> List[Dict[str, Any]]:
        """Return the SSH keys of the region."""
        return self._list_all("list keys", self._vpc.list_keys, "keys")

    def get_subnet(self, subnet_id: str) -> Dict[str, Any]:
        """Return one subnet."""
        return cast(
            Dict[str, Any], self._result("get subnet", self._vpc.get_subnet, subnet_id)
        )

    def list_instances(
        self,
        name: Optional[str] = None,
        vpc_id: Optional[str] = None,
        vpc_name: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return instances, optionally filtered by name, vpc_id, or vpc_name."""
        kwargs: Dict[str, Any] = {}
        if name is not None:
            kwargs["name"] = name
        if vpc_id is not None:
            kwargs["vpc_id"] = vpc_id
        if vpc_name is not None:
            kwargs["vpc_name"] = vpc_name
        return self._list_all(
            "list instances", self._vpc.list_instances, "instances", **kwargs
        )

    def find_instance(self, name: str) -> Optional[Dict[str, Any]]:
        """Return the instance called ``name`` (exact match), else None."""
        for item in self.list_instances(name=name):
            if item.get("name") == name:
                return item
        return None

    def create_instance(self, prototype: Dict[str, Any]) -> Dict[str, Any]:
        """Create an instance; ``prototype`` may hold user data (not logged)."""
        return cast(
            Dict[str, Any],
            self._result("create instance", self._vpc.create_instance, prototype),
        )

    def get_instance(self, instance_id: str) -> Optional[Dict[str, Any]]:
        """Return an instance, None on HTTP 404."""
        try:
            return cast(
                Optional[Dict[str, Any]],
                self._result("get instance", self._vpc.get_instance, instance_id),
            )
        except IbmcApiError as exc:
            if exc.status == 404:
                return None
            raise

    def delete_instance(self, instance_id: str) -> bool:
        """Delete an instance; False when it does not exist (HTTP 404)."""
        try:
            self._call("delete instance", self._vpc.delete_instance, instance_id)
        except IbmcApiError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    def instance_action(self, instance_id: str, action: str) -> None:
        """Run an instance action (``start``, ``stop``, ``reboot``)."""
        self._call(
            f"{action} instance",
            self._vpc.create_instance_action,
            instance_id,
            type=action,
        )

    def list_floating_ips(
        self, instance_id: str, network_interface_id: str
    ) -> List[Dict[str, Any]]:
        """Return the floating IPs bound to a network interface."""
        result = self._result(
            "list floating ips",
            self._vpc.list_instance_network_interface_floating_ips,
            instance_id=instance_id,
            network_interface_id=network_interface_id,
        )
        return list((result or {}).get("floating_ips") or [])

    def list_dns_zones(self, dns_svc_id: str) -> List[Dict[str, Any]]:
        """Return the DNS zones of a DNS Services instance."""
        result = self._result("list dns zones", self._dns.list_dnszones, dns_svc_id)
        return list((result or {}).get("dnszones") or [])

    def list_records(
        self,
        dns_svc_id: str,
        zone_id: str,
        *,
        name: Optional[str] = None,
        record_type: Optional[str] = None,
        limit: int = 1,
    ) -> List[Dict[str, Any]]:
        """Return the resource records matching ``name`` and ``record_type``."""
        kwargs: Dict[str, Any] = {
            "instance_id": dns_svc_id,
            "dnszone_id": zone_id,
            "limit": limit,
        }
        if name is not None:
            kwargs["name"] = name
        if record_type is not None:
            kwargs["type"] = record_type
        result = self._result(
            "list dns records", self._dns.list_resource_records, **kwargs
        )
        return list((result or {}).get("resource_records") or [])

    def create_record(
        self,
        dns_svc_id: str,
        zone_id: str,
        record_type: str,
        name: str,
        rdata: Any,
        ttl: int,
    ) -> None:
        """Create a DNS resource record."""
        self._call(
            "create dns record",
            self._dns.create_resource_record,
            instance_id=dns_svc_id,
            dnszone_id=zone_id,
            type=record_type,
            ttl=ttl,
            name=name,
            rdata=rdata,
        )

    def delete_record(self, dns_svc_id: str, zone_id: str, record_id: str) -> None:
        """Delete a DNS resource record."""
        self._call(
            "delete dns record",
            self._dns.delete_resource_record,
            instance_id=dns_svc_id,
            dnszone_id=zone_id,
            record_id=record_id,
        )
