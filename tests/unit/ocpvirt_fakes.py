"""In-memory fakes for the ocpvirt tests (no network, no kubeconfig)."""

from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

from cephforge.providers.ocpvirt.api import KubeApiError, Poller
from cephforge.providers.ocpvirt.config import OcpVirtConfig

PLACEHOLDER_BEARER = "placeholder-bearer-0000"
FAKE_CLOUD_DATA = "#cloud-config\nssh_authorized_keys:\n  - ssh-ed25519 FAKEKEYDATA\n"

CA_PEM = "-----BEGIN CERTIFICATE-----\nMIIFAKE\n-----END CERTIFICATE-----\n"


class FakeClock:
    """Deterministic clock; ``sleep`` advances it."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: List[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make_poller(interval: float = 10.0) -> Poller:
    clock = FakeClock()
    return Poller(interval, sleep_fn=clock.sleep, clock=clock.monotonic)


def make_config(**overrides: Any) -> OcpVirtConfig:
    """Return a valid configuration (fake host and token)."""
    values: Dict[str, Any] = dict(
        server="https://api.example.invalid:6443",
        namespace="test-ns",
        storage_class="test-sc",
        token=PLACEHOLDER_BEARER,
        network="default",
        datasources={"rhel9": "datasource://os-images/rhel9"},
        private_key_path="/keys/id_test",
    )
    values.update(overrides)
    return OcpVirtConfig(**values)


def api_error(status: Optional[int], message: str = "failed") -> KubeApiError:
    return KubeApiError(message, status)


class FakeKubeApi:
    """Stand-in for :class:`KubeApi` that keeps its objects in dictionaries.

    Creating a VirtualMachine also creates a ready VMI with an IP address.
    """

    def __init__(self) -> None:
        self.objects: Dict[Tuple[str, Optional[str], str], dict] = {}
        self.secrets: Dict[str, Any] = {}
        self.limit_ranges: List[Any] = []
        self.resource_quotas: List[Any] = []
        self.acrq_items: List[dict] = []
        self.acrq_error: Optional[Exception] = None
        self.instancetypes: List[dict] = []
        self.calls: List[Tuple[str, str]] = []
        self.next_ip = 10
        self.vm_status: Dict[str, str] = {}
        self.vm_create_failures: Dict[str, List[Exception]] = {}
        self.dv_create_failures: Dict[str, Exception] = {}
        self.dv_phase = "Succeeded"
        self.snapshot_ready = True
        self.pvcs: Dict[str, Any] = {}
        self.pvc_deleted: List[str] = []
        # Plurals whose create is stored and then fails (unknown outcome).
        self.fail_after_create: Dict[str, Exception] = {}
        self.no_ip = False
        self.secret_create_error: Optional[Exception] = None

    def names(self, plural: str) -> List[str]:
        return sorted(n for (p, _ns, n) in self.objects if p == plural)

    def count(self, op: str, plural: str = "") -> int:
        return sum(1 for o, p in self.calls if o == op and (not plural or p == plural))

    def get_object(self, group, version, plural, name, namespace=None):
        self.calls.append(("get", plural))
        if namespace is None and plural == "virtualmachineclusterinstancetypes":
            for item in self.instancetypes:
                if item["metadata"]["name"] == name:
                    return item
            return None
        return self.objects.get((plural, namespace, name))

    def list_objects(self, group, version, plural, namespace=None):
        self.calls.append(("list", plural))
        if plural == "virtualmachineclusterinstancetypes":
            return list(self.instancetypes)
        if plural == "appliedclusterresourcequotas":
            if self.acrq_error:
                raise self.acrq_error
            return list(self.acrq_items)
        return [v for (p, ns, _n), v in self.objects.items() if p == plural]

    def create_object(self, group, version, plural, namespace, body):
        name = body["metadata"]["name"]
        self.calls.append(("create", plural))
        if plural == "virtualmachines":
            queue = self.vm_create_failures.get(name)
            if queue:
                raise queue.pop(0)
        if plural == "datavolumes" and name in self.dv_create_failures:
            raise self.dv_create_failures[name]
        if (plural, namespace, name) in self.objects:
            raise api_error(409)
        body = dict(body)
        if plural == "datavolumes":
            body["status"] = {"phase": self.dv_phase}
            body["metadata"] = dict(body["metadata"], uid=f"uid-{name}")
            self.pvcs[name] = SimpleNamespace(
                metadata=SimpleNamespace(
                    name=name,
                    owner_references=[
                        SimpleNamespace(kind="DataVolume", name=name, uid=f"uid-{name}")
                    ],
                )
            )
        if plural == "volumesnapshots":
            body["status"] = {"readyToUse": self.snapshot_ready}
        if plural == "virtualmachines":
            body["status"] = {"printableStatus": self.vm_status.get(name, "Running")}
            if not self.no_ip:
                ip = f"192.0.2.{self.next_ip}"
                self.next_ip += 1
                self.objects[("virtualmachineinstances", namespace, name)] = {
                    "status": {"interfaces": [{"ipAddress": ip}], "phase": "Running"}
                }
        self.objects[(plural, namespace, name)] = body
        if plural in self.fail_after_create:
            raise self.fail_after_create[plural]

    def delete_object(self, group, version, plural, namespace, name):
        self.calls.append(("delete", plural))
        if (plural, namespace, name) not in self.objects:
            raise api_error(404)
        del self.objects[(plural, namespace, name)]
        if plural == "virtualmachines":
            self.objects.pop(("virtualmachineinstances", namespace, name), None)

    def patch_object(self, group, version, plural, namespace, name, body):
        self.calls.append(("patch", plural))
        obj = self.objects[(plural, namespace, name)]
        obj.setdefault("spec", {}).update(body.get("spec", {}))
        if plural == "virtualmachines" and body["spec"].get("running") is False:
            self.objects[("virtualmachineinstances", namespace, name)] = {
                "status": {"phase": "Succeeded"}
            }

    def create_secret(self, namespace, body):
        self.calls.append(("create", "secret"))
        if self.secret_create_error:
            raise self.secret_create_error
        name = body.metadata.name
        if name in self.secrets:
            raise api_error(409)
        self.secrets[name] = body

    def read_secret(self, name, namespace):
        return self.secrets.get(name)

    def replace_secret(self, name, namespace, body):
        self.calls.append(("replace", "secret"))
        self.secrets[name] = body

    def delete_secret(self, name, namespace):
        self.calls.append(("delete", "secret"))
        if name not in self.secrets:
            raise api_error(404)
        del self.secrets[name]

    def read_pvc(self, name, namespace):
        return self.pvcs.get(name)

    def delete_pvc(self, name, namespace):
        self.calls.append(("delete", "pvc"))
        self.pvcs.pop(name, None)
        self.pvc_deleted.append(name)

    def list_limit_ranges(self, namespace):
        return list(self.limit_ranges)

    def list_resource_quotas(self, namespace):
        return list(self.resource_quotas)


def limit_range(**limits: Dict[str, str]) -> SimpleNamespace:
    """LimitRange with ``limits`` like ``Container={"cpu": "4"}``."""
    return SimpleNamespace(
        spec=SimpleNamespace(
            limits=[
                SimpleNamespace(type=kind, max=maximum)
                for kind, maximum in limits.items()
            ]
        )
    )


def resource_quota(
    name: str,
    hard: Dict[str, str],
    used: Optional[Dict[str, str]] = None,
    scopes: Optional[List[str]] = None,
) -> SimpleNamespace:
    status = {"hard": hard, "used": used or {}}
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name),
        spec=SimpleNamespace(scopes=scopes or []),
        status=SimpleNamespace(to_dict=lambda: status),
    )


def instancetype(name: str, cpu: Any = 2, memory: str = "8Gi") -> dict:
    return {
        "metadata": {"name": name},
        "spec": {"cpu": {"guest": cpu}, "memory": {"guest": memory}},
    }
