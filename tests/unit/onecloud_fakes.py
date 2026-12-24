"""In-memory fakes for the onecloud tests (no network)."""

import itertools
import threading
from typing import Any, Dict, List, Optional

from cephforge.providers.onecloud.api import OnecloudApiError, Waiter

PLACEHOLDER_TOKEN = "placeholder-token-0000000000"
BASE_URL = "https://onecloud.example.invalid/api/v3"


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


def make_waiter(interval: float = 30.0) -> Waiter:
    clock = FakeClock()
    return Waiter(interval, sleep_fn=clock.sleep, clock=clock.monotonic)


def make_cloud_cred(**overrides: Any) -> Dict[str, Any]:
    """Return a valid unified configuration mapping (fake values)."""
    section: Dict[str, Any] = {
        "api_key": PLACEHOLDER_TOKEN,
        "base_url": BASE_URL,
        "ssh_user": "onecloud-user",
        "private_key_path": "/keys/id_test",
        "bootstrap_key_path": "/keys/id_boot",
        "bootstrap_key_password": "boot-pass-0000",
        "site": "POK",
    }
    section.update(overrides)
    return {"provider": {"onecloud": section}}


def make_vm_conf(**create: Any) -> Dict[str, Any]:
    """Return a valid VM configuration (fake ids)."""
    values: Dict[str, Any] = {
        "image_id": 537,
        "projectID": 808,
        "site": "TUC",
        "groupID": 1,
        "VLAN": 2231,
        "resources": "medium",
        "arch": "x86_64",
        "os": "RHEL",
    }
    values.update(create)
    return {"version_id": 9.8, "id": "rhel", "instance": {"create": values}}


def make_cluster(volumes: int = 2, size: int = 20) -> Dict[str, Any]:
    """Return a ``ceph-cluster`` mapping of three nodes."""
    return {
        "name": "ceph",
        "nodes": {
            "node1": {"role": ["installer", "mon"], "id": "node1"},
            "node2": {
                "role": ["osd"],
                "no-of-volumes": volumes,
                "disk-size": size,
            },
            "node3": {"role": ["client"]},
        },
    }


def image(image_id: int, name: str = "RHEL 9.8", **extra: Any) -> Dict[str, Any]:
    return {"imageid": image_id, "display_name": name, **extra}


class FakeOnecloudApi:
    """Stands in for :class:`OnecloudApi`; records calls and the cluster body."""

    def __init__(self) -> None:
        self.calls: List[tuple] = []
        self.images: List[Dict[str, Any]] = [image(537)]
        self.projects: List[Dict[str, Any]] = [{"projectid": 808}]
        self.networks: Any = {
            "data": [{"site": "TUC", "vlan": 2231}, {"site": "POK", "vlan": 2231}]
        }
        self.states: List[str] = []  # state of the first polls, then "on"
        self.reject_images: List[int] = []
        self.create_error: Optional[Exception] = None
        self.list_error: Optional[Exception] = None
        self.skip_vms: List[str] = []
        self.disk_override: Dict[str, List[int]] = {}
        self.bodies: List[Dict[str, Any]] = []
        self.deleted: List[int] = []
        self.deleted_clusters: List[int] = []
        self.clusters: List[Dict[str, Any]] = []
        self.cluster_members: Dict[int, List[int]] = {}
        self.delete_error: Optional[Exception] = None
        self.cluster_delete_error: Optional[Exception] = None
        self.keep_deleted_vms = False  # a deleted VM stays listed as running
        self._vms: Dict[int, Dict[str, Any]] = {}
        self._ids = itertools.count(100)
        self._polls = 0

    # -- lookups ------------------------------------------------------
    def list_images(self, site="", arch="", os_name=""):
        self.calls.append(("list_images", site, arch, os_name))
        return list(self.images)

    def list_projects(self, site=""):
        self.calls.append(("list_projects", site))
        return list(self.projects)

    def list_networks(self, site=""):
        self.calls.append(("list_networks", site))
        return self.networks

    # -- cluster ------------------------------------------------------
    def create_cluster(self, body):
        self.calls.append(("create_cluster",))
        self.bodies.append(body)
        if body["imageID"] in self.reject_images:
            raise OnecloudApiError(
                "POST /clusters failed with HTTP 400.", status=400, image_rejected=True
            )
        if self.create_error:
            raise self.create_error
        for entry in body["virtualMachines"]:
            if entry["vmname"] in self.skip_vms:
                continue
            vmid = next(self._ids)
            sizes = self.disk_override.get(
                entry["vmname"], [d["size_gb"] for d in entry.get("disks", [])]
            )
            self._vms[vmid] = {
                "vmid": vmid,
                "vmname": entry["vmname"],
                "state": "on",
                "network": {
                    "ipaddr": f"10.0.0.{vmid - 99}",
                    "hostname": entry["vmname"],
                    "netmask": "255.255.255.0",
                },
                "resources": {"disk": [100, *sizes, 0]},
            }
        return 7

    def add_cluster(self, cluster_id, name, vm_names):
        """Register an existing cluster with VMs of the given names."""
        self.clusters.append({"clusterid": cluster_id, "cluster_name": name})
        members = []
        for vm_name in vm_names:
            vmid = next(self._ids)
            members.append(vmid)
            self._vms[vmid] = {
                "vmid": vmid,
                "vmname": vm_name,
                "state": "on",
                "network": {"ipaddr": f"10.0.1.{vmid - 99}"},
            }
        self.cluster_members[cluster_id] = members

    def list_clusters(self):
        self.calls.append(("list_clusters",))
        return [dict(cluster) for cluster in self.clusters]

    def delete_cluster(self, cluster_id):
        self.calls.append(("delete_cluster", cluster_id))
        if self.cluster_delete_error:
            raise self.cluster_delete_error
        self.deleted_clusters.append(cluster_id)
        return True

    def list_cluster_vms(self, cluster_id):
        self.calls.append(("list_cluster_vms", cluster_id))
        if self.list_error:
            raise self.list_error
        self._polls += 1
        if cluster_id in self.cluster_members:
            return [dict(self._vms[v]) for v in self.cluster_members[cluster_id]]
        vms = [dict(vm) for vm in self._vms.values()]
        if self._polls <= len(self.states):
            for vm in vms:
                vm["state"] = self.states[self._polls - 1]
        return vms

    def get_vm(self, vmid):
        self.calls.append(("get_vm", vmid))
        return dict(self._vms[vmid])

    def delete_vm(self, vmid):
        self.calls.append(("delete_vm", vmid))
        if self.delete_error:
            raise self.delete_error
        self.deleted.append(vmid)
        if vmid in self._vms and not self.keep_deleted_vms:
            self._vms[vmid]["state"] = "deleted"
        return vmid in self._vms
