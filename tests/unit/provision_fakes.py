"""Fakes shared by the provisioner and CLI tests (no network, no SSH)."""

from typing import Any, Dict, List, Optional

from cephforge.core.exceptions import NodeError, SSHError
from cephforge.core.models import ClusterNode, RolesContainer
from cephforge.providers.base import CloudProvider, DestroyResult, SSHSettings
from cephforge.providers.prereq import BOOT_ID_FILE

KEY_PATH = "/keys/id_test"


class FakeVM:
    """Provider VM object with the attributes of the VMNode contract."""

    def __init__(
        self,
        node_id,
        ip_address,
        roles=None,
        volumes=0,
        subnet="10.1.0.0/24",
        hostname=None,
    ):
        self.id = node_id
        self.ip_address = ip_address
        self.hostname = hostname or f"{node_id}-vm"
        self.vmname = self.hostname
        self.subnet = subnet
        self.role = RolesContainer(roles)
        self.no_of_volumes = volumes
        self.ipv6_address = None
        self.ipv6_subnet = None
        self.deleted = False

    def delete(self):
        self.deleted = True


class FakeProvider(CloudProvider):
    """Provider whose behaviour is set through class attributes by the tests."""

    name = "fake"
    post_create_wait_seconds = 15
    # cluster name -> list of FakeVM kwargs
    layout: Dict[str, List[Dict[str, Any]]] = {}
    fail_on_cluster: Optional[str] = None
    validate_error: Optional[Exception] = None
    ssh: SSHSettings = SSHSettings(username="cephuser", private_key_path=KEY_PATH)
    instances: List["FakeProvider"] = []

    def __init__(self, cloud_cred=None, custom_config=None, **_kwargs):
        self.cloud_cred = cloud_cred
        self.custom_config = custom_config
        self.calls: List[Dict[str, Any]] = []
        self.vms: List[FakeVM] = []
        FakeProvider.instances.append(self)

    def validate_credentials(self):
        if self.validate_error:
            raise self.validate_error

    def create_nodes(
        self, cluster_conf, vm_conf, run_id, instances_name, custom_config
    ):
        name = cluster_conf.get("name", "ceph")
        self.calls.append(
            {
                "cluster": name,
                "cluster_conf": cluster_conf,
                "vm_conf": vm_conf,
                "run_id": run_id,
                "instances_name": instances_name,
                "custom_config": custom_config,
            }
        )
        if name == self.fail_on_cluster:
            raise NodeError("Required number of nodes not created")
        vms = {}
        for spec in self.layout.get(name, []):
            vm = FakeVM(**spec)
            self.vms.append(vm)
            vms[vm.id] = vm
        return vms

    def destroy_nodes(self, cluster_conf, instances_name, custom_config, dry_run=False):
        name = cluster_conf.get("name", "ceph")
        self.calls.append(
            {
                "cluster": name,
                "cluster_conf": cluster_conf,
                "instances_name": instances_name,
                "custom_config": custom_config,
                "dry_run": dry_run,
            }
        )
        return DestroyResult()

    # layout of the existing systems for discover_nodes (same as ``layout``)
    discover_error: Optional[Exception] = None
    discover_run: str = "RUN123"

    def discover_nodes(self, cluster_conf, instances_name, custom_config, run_id=None):
        name = cluster_conf.get("name", "ceph")
        self.calls.append(
            {
                "cluster": name,
                "discover": True,
                "instances_name": instances_name,
                "custom_config": custom_config,
                "run_id": run_id,
            }
        )
        if self.discover_error:
            raise self.discover_error
        vms = {}
        for spec in self.layout.get(name, []):
            vm = FakeVM(**spec)
            self.vms.append(vm)
            vms[vm.id] = vm
        return run_id or self.discover_run, vms

    def ssh_settings(self, vm_node):
        return self.ssh


def reset_provider(**attrs):
    """Reset the class-level settings of :class:`FakeProvider`."""
    defaults = {
        "post_create_wait_seconds": 15,
        "layout": {},
        "fail_on_cluster": None,
        "validate_error": None,
        "discover_error": None,
        "discover_run": "RUN123",
        "ssh": SSHSettings(username="cephuser", private_key_path=KEY_PATH),
        "instances": [],
    }
    defaults.update(attrs)
    for key, value in defaults.items():
        setattr(FakeProvider, key, value)


class FakeSSH:
    """Replaces the SSH methods of ClusterNode; configured per node id."""

    def __init__(self):
        self.connect_fail: Dict[str, str] = {}
        self.disks: Dict[str, List[str]] = {}
        self.disk_fail: Dict[str, str] = {}
        self.hostnames: Dict[str, str] = {}
        self.connected: List[str] = []
        self.closed: List[str] = []
        self.commands: List[str] = []
        self.boots: Dict[str, int] = {}

    def install(self, monkeypatch):
        fake = self

        def connect(node, root=False):
            if node.id in fake.connect_fail:
                raise SSHError(fake.connect_fail[node.id])
            fake.connected.append(node.id)

        def exec_command(node, cmd, timeout=600, check_ec=True, as_root=False):
            fake.commands.append(cmd)
            if BOOT_ID_FILE in cmd:
                # A new boot id on every read, so a reboot is always detected.
                fake.boots[node.id] = fake.boots.get(node.id, 0) + 1
                return f"boot-{node.id}-{fake.boots[node.id]}\n", "", 0
            if "tc qdisc show" in cmd:
                return "qdisc netem 8001: root\n", "", 0
            return fake.hostnames.get(node.id, f"{node.id}.example.com") + "\n", "", 0

        def get_data_disks(node):
            if node.id in fake.disk_fail:
                raise SSHError(fake.disk_fail[node.id])
            return list(fake.disks.get(node.id, []))

        def close(node):
            fake.closed.append(node.id)

        monkeypatch.setattr(ClusterNode, "connect", connect)
        monkeypatch.setattr(ClusterNode, "exec_command", exec_command)
        monkeypatch.setattr(ClusterNode, "get_data_disks", get_data_disks)
        monkeypatch.setattr(ClusterNode, "close", close)
        return self
