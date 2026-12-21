"""Lookup of the VPC resources (VPC, subnet, security group, image, SSH key).

:class:`ResourceResolver` resolves each name once per run (not once per node),
follows the pagination and caches only successful lookups; concurrent fills at
worst repeat one read-only query.
"""

import threading
from typing import Any, Callable, Dict, List, Tuple, TypeVar, cast

from cephforge.core.logger import get_logger
from cephforge.providers.ibmc.api import IbmcApi, IbmcResourceNotFound

logger = get_logger("providers.ibmc.lookup")

T = TypeVar("T")


class ResourceResolver:
    """Resolve resource names to the IBM Cloud objects of one VPC."""

    def __init__(self, api: IbmcApi, vpc_name: str) -> None:
        self._api = api
        self._vpc_name = vpc_name
        self._cache: Dict[Tuple[str, str], Any] = {}
        self._lock = threading.Lock()

    def _cached(self, kind: str, name: str, finder: Callable[[], T]) -> T:
        key = (kind, name)
        with self._lock:
            if key in self._cache:
                return cast(T, self._cache[key])
        value = finder()
        with self._lock:
            self._cache[key] = value
        return value

    @staticmethod
    def _by_name(kind: str, name: str, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        for item in items:
            if item.get("name") == name and item.get("id"):
                return item
        raise IbmcResourceNotFound(f"Failed to find the {kind} {name!r}.")

    def vpc_id(self) -> str:
        """Return the id of the VPC."""
        return self._cached(
            "vpc",
            self._vpc_name,
            lambda: str(
                self._by_name("VPC", self._vpc_name, self._api.list_vpcs())["id"]
            ),
        )

    def subnet(self, name: str) -> Dict[str, Any]:
        """Return the subnet ``name`` of the VPC (id, zone, CIDR, ...)."""
        return self._cached(
            "subnet",
            name,
            lambda: self._by_name(
                "subnet", name, self._api.list_subnets(self.vpc_id())
            ),
        )

    def security_group_id(self, name: str) -> str:
        """Return the id of the security group ``name`` of the VPC."""
        return self._cached(
            "security_group",
            name,
            lambda: str(
                self._by_name(
                    "security group",
                    name,
                    self._api.list_security_groups(self.vpc_id()),
                )["id"]
            ),
        )

    def image_id(self, name: str) -> str:
        """Return the id of the image ``name``."""
        return self._cached(
            "image",
            name,
            lambda: str(
                self._by_name("image", name, self._api.list_images(name))["id"]
            ),
        )

    def key_id(self, name: str) -> str:
        """Return the id of the SSH key ``name``."""
        return self._cached(
            "key",
            name,
            lambda: str(self._by_name("SSH key", name, self._api.list_keys())["id"]),
        )
