"""DNS A/PTR records of the ibmc nodes (IBM Cloud DNS Services).

The records of a node are managed as follows:

* creating the records of a node first removes stale records for the same IP
  (PTR, and the A record it points to) and for the same name, then creates
  the A record ``<node>`` and the PTR record ``<ip>`` -> ``<node>.<zone>``;
* removing a node deletes its A record and the linked PTR record.

The zone id lookup is cached per :class:`DnsRecords` instance (not per
process), and the retry of the whole replace operation is bounded (5 attempts,
10 s doubling).
"""

import threading
import time
from typing import Any, Callable, Dict, Optional

from ibm_cloud_networking_services.dns_svcs_v1 import (
    ResourceRecordInputRdataRdataARecord,
    ResourceRecordInputRdataRdataPtrRecord,
)

from cephforge.core.logger import get_logger
from cephforge.providers.common import retry
from cephforge.providers.ibmc.api import IbmcApi, IbmcApiError, IbmcResourceNotFound

logger = get_logger("providers.ibmc.dns")

RECORD_TTL = 900
DNS_RETRY_TRIES = 5
DNS_RETRY_DELAY = 10.0


class DnsRecords:
    """Create and remove the DNS records of nodes in one DNS zone."""

    def __init__(
        self,
        api: IbmcApi,
        zone_name: str,
        dns_svc_id: str,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._api = api
        self.zone_name = zone_name
        self.dns_svc_id = dns_svc_id
        self._sleep = sleep_fn
        self._zone_id: Optional[str] = None
        self._lock = threading.Lock()

    def zone_id(self) -> str:
        """Return the id of the zone (looked up once, only successes cached).

        Raises:
            IbmcResourceNotFound: If the zone does not exist in the service.
        """
        with self._lock:
            if self._zone_id:
                return self._zone_id
        zones = self._api.list_dns_zones(self.dns_svc_id)
        for zone in zones:
            if zone.get("name") == self.zone_name and zone.get("id"):
                with self._lock:
                    self._zone_id = str(zone["id"])
                return self._zone_id
        raise IbmcResourceNotFound(f"DNS zone {self.zone_name!r} was not found.")

    def _first(
        self, zone_id: str, name: str, record_type: str
    ) -> Optional[Dict[str, Any]]:
        records = self._api.list_records(
            self.dns_svc_id, zone_id, name=name, record_type=record_type, limit=1
        )
        return records[0] if records else None

    def _relative_name(self, fqdn: str) -> str:
        """Return the record name of ``fqdn`` relative to the zone."""
        suffix = f".{self.zone_name}"
        if fqdn.endswith(suffix):
            return fqdn[: -len(suffix)]
        return fqdn.split(".")[0]

    def add_node_records(self, node_name: str, node_ip: str) -> None:
        """Replace the A and PTR records of a node (bounded retry).

        Raises:
            IbmcApiError: If the DNS API keeps failing.
            IbmcResourceNotFound: If the zone does not exist.
        """
        retry(
            (IbmcApiError,),
            tries=DNS_RETRY_TRIES,
            delay=DNS_RETRY_DELAY,
            sleep_fn=self._sleep,
        )(self._replace_records)(node_name, node_ip)

    def _replace_records(self, node_name: str, node_ip: str) -> None:
        logger.debug("Creating DNS records of %s", node_name)
        zone_id = self.zone_id()

        # A stale PTR record of the (re-used) IP and the A record it points to.
        ptr = self._first(zone_id, node_ip, "PTR")
        a_record = None
        ptrdname = ((ptr or {}).get("rdata") or {}).get("ptrdname")
        if ptrdname:
            a_record = self._first(zone_id, self._relative_name(ptrdname), "A")
        if not a_record:
            a_record = self._first(zone_id, node_name, "A")

        for record, label in ((a_record, "A"), (ptr, "PTR")):
            if record and record.get("id"):
                logger.info("Replacing existing %s record of %s", label, node_name)
                self._api.delete_record(self.dns_svc_id, zone_id, record["id"])

        logger.info("Creating A and PTR records of %s", node_name)
        self._api.create_record(
            self.dns_svc_id,
            zone_id,
            "A",
            node_name,
            ResourceRecordInputRdataRdataARecord(node_ip),
            RECORD_TTL,
        )
        self._api.create_record(
            self.dns_svc_id,
            zone_id,
            "PTR",
            node_ip,
            ResourceRecordInputRdataRdataPtrRecord(f"{node_name}.{self.zone_name}"),
            RECORD_TTL,
        )

    def remove_node_records(self, node_name: str) -> None:
        """Delete the A record of ``node_name`` and its linked PTR record.

        Nothing happens when the node has no A record.
        """
        zone_id = self.zone_id()
        record = self._first(zone_id, node_name, "A")
        if not record:
            logger.debug("No DNS records found for %s", node_name)
            return
        linked = record.get("linked_ptr_record") or {}
        if linked.get("id"):
            logger.info("Deleting the PTR record of %s", node_name)
            self._api.delete_record(self.dns_svc_id, zone_id, linked["id"])
        logger.info("Deleting the A record of %s", node_name)
        self._api.delete_record(self.dns_svc_id, zone_id, record["id"])
