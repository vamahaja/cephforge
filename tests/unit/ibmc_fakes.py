"""In-memory fakes for the ibmc tests (no network, no IBM SDK calls)."""

import itertools
import threading
from typing import Any, Dict, List, Optional

from cephforge.providers.ibmc.api import IbmcApiError, Waiter
from cephforge.providers.ibmc.config import IbmcConfig, IbmcPlatform

PLACEHOLDER_IAM = "placeholder-iam-0000000000"
FAKE_CLOUD_DATA = "#cloud-config\nssh_authorized_keys:\n  - ssh-ed25519 FAKEKEYDATA\n"

VPC_NAME = "test-vpc"
ZONE_NAME = "test.example.invalid"
DNS_SVC_ID = "dns-svc-0001"
REGION_URL = "https://test.iaas.example.invalid/v1"
SUBNETS = {
    "test-1": "sn-1",
    "test-2": "sn-2",
    "test-3": "sn-3",
}


class FakeClock:
    """Deterministic clock; ``sleep`` advances it."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: List[float] = []
        self._lock = threading.Lock()

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.sleeps.append(seconds)
            self.now += seconds


def make_waiter(interval: float = 5.0) -> Waiter:
    clock = FakeClock()
    return Waiter(interval, sleep_fn=clock.sleep, clock=clock.monotonic)


def make_cloud_cred(**overrides: Any) -> Dict[str, Any]:
    """Return a valid unified configuration mapping (fake values)."""
    section: Dict[str, Any] = {
        "api_key": PLACEHOLDER_IAM,
        "service_url": REGION_URL,
        "resource_group_id": "rg-000001",
        "dns_svc_id": DNS_SVC_ID,
        "zone_name": ZONE_NAME,
        "vpc_name": VPC_NAME,
        "zone_id_model_name": "test-1",
        "private_key_path": "/keys/id_test",
    }
    section.update(overrides)
    return {"provider": {"ibmc": section}}


def make_platform(**overrides: Any) -> Dict[str, Any]:
    """Return a valid platform mapping (``conf/providers/ibmc/<name>.yaml`` content)."""
    data: Dict[str, Any] = {
        "vpc_name": VPC_NAME,
        "service_url": REGION_URL,
        "dns_zone_name": ZONE_NAME,
        "datacenters": ["test-1", "test-2", "test-3"],
        "networks": dict(SUBNETS),
        "private_key": "test-key",
        "security_group": "test-sg",
        "profile": "bx2-2x8",
    }
    data.update(overrides)
    return data


def make_config(**overrides: Any) -> IbmcConfig:
    """Return a valid config for the default (test-1) datacenter."""
    values: Dict[str, Any] = dict(
        access_key=PLACEHOLDER_IAM,
        service_url=REGION_URL,
        dns_zone_name=ZONE_NAME,
        vpc_name=VPC_NAME,
        zone="test-1",
        resource_group_id="rg-000001",
        dns_svc_id=DNS_SVC_ID,
        private_key_path="/keys/id_test",
        available_datacenters=["test-1", "test-2", "test-3"],
        platform=IbmcPlatform.from_mapping(make_platform()),
        profile="bx2-2x8",
    )
    values.update(overrides)
    return IbmcConfig(**values)


def make_vm_conf(**create: Any) -> Dict[str, Any]:
    """Return a valid VM configuration."""
    values: Dict[str, Any] = {"image-name": "rhel-9"}
    values.update(create)
    return {"instance": {"create": values, "setup": FAKE_CLOUD_DATA}}


def make_cluster(**nodes: Any) -> Dict[str, Any]:
    """Return a ``ceph-cluster`` mapping; defaults to three simple nodes."""
    if not nodes:
        nodes = {
            "node1": {"role": ["mon", "mgr", "installer"]},
            "node2": {"role": ["osd"], "no-of-volumes": 2, "disk-size": 20},
            "node3": {"role": ["client"]},
        }
    return {"ceph-cluster": {"name": "ceph", "nodes": nodes}}


def sdk_error(status: Optional[int], message: str = "failed") -> IbmcApiError:
    return IbmcApiError(message, status)


class FakeIbmcApi:
    """Stand-in for :class:`IbmcApi` that keeps everything in dictionaries.

    Creating an instance makes it ``running`` right away with a private IP
    and the volumes of the prototype.

    Failure injection:
        ``create_errors``   exceptions raised by successive create calls
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.vpcs = [{"name": VPC_NAME, "id": "vpc-1"}]
        self.subnets = [
            {
                "name": name,
                "id": f"id-{name}",
                "zone": {"name": zone},
                "ipv4_cidr_block": f"10.{idx}.0.0/24",
            }
            for idx, (zone, name) in enumerate(SUBNETS.items(), start=1)
        ]
        self.security_groups = [{"name": "test-sg", "id": "sg-1"}]
        self.images = [
            {"name": "rhel-9", "id": "img-9"},
            {"name": "rhel-10", "id": "img-10"},
        ]
        self.keys = [{"name": "test-key", "id": "key-1"}]
        self.zones = [{"name": ZONE_NAME, "id": "zone-1"}]
        self.records: Dict[str, Dict[str, Any]] = {}
        self.instances: Dict[str, Dict[str, Any]] = {}
        self.prototypes: List[Dict[str, Any]] = []
        self.deleted: List[str] = []
        self.actions: List[tuple] = []
        self.floating: List[Dict[str, Any]] = []
        self.create_errors: List[Exception] = []
        self.instance_status = "running"
        self.stuck_deleting = False
        self.dns_errors: List[Exception] = []
        self._ids = itertools.count(1)
        self._record_ids = itertools.count(1)
        self.calls: List[str] = []

    def _log(self, name: str) -> None:
        with self.lock:
            self.calls.append(name)

    def list_vpcs(self):
        self._log("list_vpcs")
        return list(self.vpcs)

    def list_subnets(self, vpc_id):
        self._log("list_subnets")
        return list(self.subnets)

    def list_security_groups(self, vpc_id):
        self._log("list_security_groups")
        return list(self.security_groups)

    def list_images(self, name):
        self._log("list_images")
        return [i for i in self.images if i["name"] == name]

    def list_keys(self):
        self._log("list_keys")
        return list(self.keys)

    def get_subnet(self, subnet_id):
        self._log("get_subnet")
        for subnet in self.subnets:
            if subnet["id"] == subnet_id:
                return dict(subnet)
        raise sdk_error(404)

    def list_instances(self, name=None, vpc_id=None, vpc_name=None):
        self._log("list_instances")
        with self.lock:
            items = list(self.instances.values())
            if name is not None:
                items = [inst for inst in items if inst.get("name") == name]
            if vpc_id is not None:
                items = [
                    inst
                    for inst in items
                    if (inst.get("vpc") or {}).get("id") == vpc_id
                ]
            if vpc_name is not None:
                items = [
                    inst
                    for inst in items
                    if (inst.get("vpc") or {}).get("name") == vpc_name
                ]
            return [dict(inst) for inst in items]

    def find_instance(self, name):
        self._log("find_instance")
        with self.lock:
            for instance in self.instances.values():
                if instance["name"] == name:
                    return dict(instance)
        return None

    def _build_instance(self, prototype: Dict[str, Any]) -> Dict[str, Any]:
        number = next(self._ids)
        attachments = [
            {
                "type": "boot",
                "volume": {
                    "name": prototype["boot_volume_attachment"]["volume"]["name"]
                },
            }
        ]
        attachments += [
            {"type": "data", "volume": {"name": v["volume"]["name"]}}
            for v in prototype["volume_attachments"]
        ]
        subnet_id = prototype["primary_network_interface"]["subnet"]["id"]
        vpc_id = prototype.get("vpc", {}).get("id") or "vpc-1"
        return {
            "id": f"vsi-{number}",
            "name": prototype["name"],
            "status": self.instance_status,
            "zone": prototype["zone"],
            "vpc": {"id": vpc_id, "name": VPC_NAME},
            "primary_network_interface": {
                "id": f"nic-{number}",
                "subnet": {"id": subnet_id},
                "primary_ip": {"address": f"10.0.0.{number}"},
            },
            "volume_attachments": attachments,
        }

    def create_instance(self, prototype):
        self._log("create_instance")
        with self.lock:
            self.prototypes.append(prototype)
            error = self.create_errors.pop(0) if self.create_errors else None
        if error is not None:
            raise error
        instance = self._build_instance(prototype)
        with self.lock:
            self.instances[instance["id"]] = instance
        return dict(instance)

    def get_instance(self, instance_id):
        self._log("get_instance")
        with self.lock:
            instance = self.instances.get(instance_id)
            return dict(instance) if instance is not None else None

    def delete_instance(self, instance_id):
        self._log("delete_instance")
        with self.lock:
            if instance_id not in self.instances:
                return False
            self.deleted.append(instance_id)
            if not self.stuck_deleting:
                del self.instances[instance_id]
        return True

    def instance_action(self, instance_id, action):
        self._log("instance_action")
        with self.lock:
            self.actions.append((instance_id, action))
            instance = self.instances[instance_id]
            instance["status"] = "stopped" if action == "stop" else "running"

    def list_floating_ips(self, instance_id, network_interface_id):
        self._log("list_floating_ips")
        return list(self.floating)

    def list_dns_zones(self, dns_svc_id):
        self._log("list_dns_zones")
        return list(self.zones)

    def list_records(
        self, dns_svc_id, zone_id, *, name=None, record_type=None, limit=1
    ):
        self._log("list_records")
        with self.lock:
            found = [
                dict(r)
                for r in self.records.values()
                if (name is None or r["name"] == name)
                and (record_type is None or r["type"] == record_type)
            ]
        return found[:limit]

    def create_record(self, dns_svc_id, zone_id, record_type, name, rdata, ttl):
        self._log("create_record")
        with self.lock:
            if self.dns_errors:
                raise self.dns_errors.pop(0)
            record_id = f"rec-{next(self._record_ids)}"
            record = {
                "id": record_id,
                "type": record_type,
                "name": name,
                "rdata": dict(vars(rdata)),
                "ttl": ttl,
            }
            if record_type == "A":
                record["linked_ptr_record"] = None
            self.records[record_id] = record
            if record_type == "PTR":
                for other in self.records.values():
                    ptr = other.get("rdata", {}).get("ip")
                    if other["type"] == "A" and ptr == name:
                        other["linked_ptr_record"] = {"id": record_id, "name": name}

    def delete_record(self, dns_svc_id, zone_id, record_id):
        self._log("delete_record")
        with self.lock:
            self.records.pop(record_id, None)
