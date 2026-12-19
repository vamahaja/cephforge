"""LimitRange and ResourceQuota pre-checks for the ocpvirt provider.

:class:`QuotaChecker` fails early, before any resource is created, when the
requested layout cannot fit the namespace:

* custom cpu/memory sizing (plus the launcher bump) must stay within the
  LimitRange ``max`` of the namespace;
* the estimated PVC count, storage, CPU and memory must fit the remaining
  ``ResourceQuota`` / OpenShift ``AppliedClusterResourceQuota`` allowance.
  Quotas scoped only to ``Terminating`` pods are ignored because virt-launcher
  pods are ``NotTerminating``. Keys that are not limited are skipped.
"""

from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from kubernetes.utils.quantity import parse_quantity

from cephforge.core.exceptions import ProviderError, ValidationError
from cephforge.core.logger import get_logger
from cephforge.providers.ocpvirt.api import KubeApi
from cephforge.providers.ocpvirt.resources import (
    INSTANCETYPE_GROUP,
    INSTANCETYPE_PLURAL,
    INSTANCETYPE_VERSION,
    RESOURCE_CPU_BUMP,
    RESOURCE_MEMORY_BUMP_GI,
    disk_size_str,
    domain_resources,
)

logger = get_logger("providers.ocpvirt.quota")

DEFAULT_ROOT_DISK_SIZE = "80Gi"
DEFAULT_DISK_SIZE_GIB = 15

_GIB = 1024**3


def quantity_to_bytes(value: Any) -> int:
    """Parse a Kubernetes quantity (or raw byte count) to integer bytes."""
    try:
        return int(parse_quantity(str(value)))
    except Exception as exc:
        raise ProviderError("Unable to parse a quota quantity.") from exc


def quantity_to_millicores(value: Any) -> int:
    """Parse a Kubernetes CPU quantity (``2``, ``500m``, ``1.5``) to millicores."""
    try:
        return int(parse_quantity(str(value)) * 1000)
    except Exception as exc:
        raise ProviderError("Unable to parse a CPU quota quantity.") from exc


def format_bytes_gib(num_bytes: int) -> str:
    """Format a byte count for quota messages (``12Gi`` / ``1.50Gi``)."""
    gib = num_bytes / float(_GIB)
    if abs(gib - round(gib)) < 1e-9:
        return f"{int(round(gib))}Gi"
    return f"{gib:.2f}Gi"


def format_cpu_millicores(millicores: int) -> str:
    """Format millicores as cores for quota messages."""
    if millicores % 1000 == 0:
        return str(millicores // 1000)
    return f"{millicores / 1000.0:.3f}".rstrip("0").rstrip(".")


def storage_class_quota_key(storage_class: str) -> str:
    """Return the StorageClass scoped ``requests.storage`` quota key."""
    return f"{storage_class}.storageclass.storage.k8s.io/requests.storage"


def _get(obj: Any, name: str) -> Any:
    """Read ``name`` from a client model object or a plain dict."""
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


class QuotaChecker:
    """LimitRange / ResourceQuota checks for one namespace."""

    def __init__(self, api: KubeApi, namespace: str, storage_class: str = "") -> None:
        self.api = api
        self.namespace = namespace
        self.storage_class = storage_class

    def namespace_resource_max(self) -> Dict[str, str]:
        """Return the tightest Container/Pod cpu and memory ``max`` (may be {})."""
        container_max: Dict[str, str] = {}
        pod_max: Dict[str, str] = {}
        for limit_range in self.api.list_limit_ranges(self.namespace):
            spec = _get(limit_range, "spec")
            for limit in (_get(spec, "limits") if spec else None) or []:
                maximum = _get(limit, "max")
                if not maximum:
                    continue
                entry = {
                    key: str(maximum[key])
                    for key in ("cpu", "memory")
                    if maximum.get(key) is not None
                }
                kind = _get(limit, "type")
                if kind == "Container":
                    container_max.update(entry)
                elif kind == "Pod":
                    pod_max.update(entry)

        result: Dict[str, str] = {}
        for key, convert in (
            ("cpu", quantity_to_millicores),
            ("memory", quantity_to_bytes),
        ):
            candidates = [v for v in (container_max.get(key), pod_max.get(key)) if v]
            if candidates:
                result[key] = min(candidates, key=convert)
        return result

    def validate_limitrange(self, cpu: int, memory: str) -> None:
        """Fail when guest cpu/memory plus the bump exceed the LimitRange max.

        Raises:
            ValidationError: If the bumped requests exceed the namespace max.
        """
        caps = self.namespace_resource_max()
        if not caps:
            logger.warning(
                "No LimitRange max found in namespace %s; "
                "skipping the custom resource check",
                self.namespace,
            )
            return

        requests = domain_resources(int(cpu), memory)["requests"]
        errors = []
        if "cpu" in caps and quantity_to_millicores(
            requests["cpu"]
        ) > quantity_to_millicores(caps["cpu"]):
            errors.append(
                f"cpu {cpu} (+{RESOURCE_CPU_BUMP} bump -> {requests['cpu']}) "
                f"exceeds the LimitRange max {caps['cpu']}"
            )
        if "memory" in caps and quantity_to_bytes(
            requests["memory"]
        ) > quantity_to_bytes(caps["memory"]):
            errors.append(
                f"memory {memory} (+{RESOURCE_MEMORY_BUMP_GI}Gi bump -> "
                f"{requests['memory']}) exceeds the LimitRange max {caps['memory']}"
            )
        if errors:
            raise ValidationError(
                "ocpvirt custom resources exceed the namespace LimitRange max: "
                + "; ".join(errors)
                + ". Lower ocpvirt_cpu/ocpvirt_memory or raise the LimitRange max."
            )

    @staticmethod
    def estimate_pvc_requirement(nodes: Sequence[Mapping[str, Any]]) -> int:
        """Estimate the peak PVC count.

        Each node needs one root DataVolume PVC plus one per extra volume; CDI
        import may temporarily create prime/scratch PVCs, so the peak is about
        twice the final count.
        """
        final = sum(1 + int(node.get("no-of-volumes") or 0) for node in nodes)
        return final * 2

    @staticmethod
    def estimate_storage_bytes(
        nodes: Sequence[Mapping[str, Any]], root_disk_size: Any = None
    ) -> int:
        """Estimate the peak bytes charged against the StorageClass quota.

        Root disks may need a CDI clone/scratch copy (2x); blank data volumes
        are charged once.
        """
        root_bytes = quantity_to_bytes(
            disk_size_str(root_disk_size, DEFAULT_ROOT_DISK_SIZE)
        )
        total = 0
        for node in nodes:
            total += 2 * root_bytes
            count = int(node.get("no-of-volumes") or 0)
            if count <= 0:
                continue
            size = node.get("disk-size") or DEFAULT_DISK_SIZE_GIB
            total += count * quantity_to_bytes(disk_size_str(size, "15Gi"))
        return total

    def estimate_compute(
        self,
        node_count: int,
        *,
        cpu: Optional[int] = None,
        memory: Optional[str] = None,
        instancetype: Optional[str] = None,
    ) -> Dict[str, int]:
        """Estimate virt-launcher CPU (millicores) and memory (bytes) in total.

        Custom sizing charges guest + launcher bump (the same values as
        ``domain.resources``); instance types charge the guest sizing only.

        Raises:
            ProviderError: If the instance type cannot be read or lacks
                ``spec.cpu.guest`` / ``spec.memory.guest``.
            ValidationError: If neither cpu+memory nor an instance type is given.
        """
        if node_count <= 0:
            return {"cpu_millicores": 0, "memory_bytes": 0}

        if cpu is not None and memory is not None:
            requests = domain_resources(int(cpu), str(memory))["requests"]
            per_cpu = quantity_to_millicores(requests["cpu"])
            per_mem = quantity_to_bytes(requests["memory"])
        elif instancetype:
            instance = self.api.get_object(
                INSTANCETYPE_GROUP,
                INSTANCETYPE_VERSION,
                INSTANCETYPE_PLURAL,
                instancetype,
            )
            if instance is None:
                raise ProviderError("The instance type could not be read.")
            spec = instance.get("spec") or {}
            guest_cpu = (spec.get("cpu") or {}).get("guest")
            guest_mem = (spec.get("memory") or {}).get("guest")
            if guest_cpu is None or guest_mem is None:
                raise ProviderError(
                    "The instance type has no spec.cpu.guest or spec.memory.guest."
                )
            per_cpu = quantity_to_millicores(guest_cpu)
            per_mem = quantity_to_bytes(guest_mem)
        else:
            raise ValidationError(
                "Compute estimation requires cpu+memory or an instance type."
            )
        return {
            "cpu_millicores": per_cpu * node_count,
            "memory_bytes": per_mem * node_count,
        }

    @staticmethod
    def _scopes(obj: Any) -> List[str]:
        """Return quota scope names of a ResourceQuota or ACRQ object."""
        if isinstance(obj, Mapping):
            spec = obj.get("spec") or {}
            scopes = (spec.get("quota") or {}).get("scopes") or spec.get("scopes") or []
            return [str(s) for s in scopes if s is not None]
        scopes = getattr(getattr(obj, "spec", None), "scopes", None) or []
        return [str(getattr(s, "value", s)) for s in scopes if s is not None]

    @staticmethod
    def _terminating_only(scopes: List[str]) -> bool:
        """True when the quota only matches ``Terminating`` pods."""
        normalized = {str(s).split(".")[-1] for s in scopes}
        return bool(normalized) and normalized == {"Terminating"}

    def collect_quota_statuses(self) -> List[Tuple[str, Dict[str, Any]]]:
        """Return ``[(label, status), ...]`` for ResourceQuota and ACRQ sources."""
        statuses: List[Tuple[str, Dict[str, Any]]] = []
        try:
            for quota in self.api.list_resource_quotas(self.namespace):
                label = f"ResourceQuota/{quota.metadata.name}"
                if self._terminating_only(self._scopes(quota)):
                    logger.info("Skipping %s (Terminating scope only)", label)
                    continue
                status = quota.status.to_dict() if quota.status else {}
                statuses.append((label, status))
        except Exception:
            logger.warning(
                "Unable to list ResourceQuota in %s; details at debug level",
                self.namespace,
            )
            logger.debug("ResourceQuota listing failed", exc_info=True)

        try:
            items = self.api.list_objects(
                "quota.openshift.io",
                "v1",
                "appliedclusterresourcequotas",
                self.namespace,
            )
            for item in items:
                name = (item.get("metadata") or {}).get("name", "unknown")
                label = f"AppliedClusterResourceQuota/{name}"
                if self._terminating_only(self._scopes(item)):
                    logger.info("Skipping %s (Terminating scope only)", label)
                    continue
                statuses.append((label, (item.get("status") or {}).get("total") or {}))
        except Exception:
            logger.debug("AppliedClusterResourceQuota not available", exc_info=True)
        return statuses

    @staticmethod
    def _remaining(status: Mapping[str, Any], key: str, kind: str) -> Optional[int]:
        """Return the remaining quota for ``key`` (None when not limited)."""
        hard = (status or {}).get("hard") or {}
        used = (status or {}).get("used") or {}
        if key not in hard:
            return None
        used_value = used.get(key) or 0
        if kind == "count":
            try:
                return int(hard[key]) - int(used_value)
            except (TypeError, ValueError) as exc:
                raise ProviderError("Unable to parse a quota count.") from exc
        if kind == "cpu":
            return quantity_to_millicores(hard[key]) - quantity_to_millicores(
                used_value
            )
        return quantity_to_bytes(hard[key]) - quantity_to_bytes(used_value)

    def _checks(
        self,
        pvc_needed: int,
        storage_bytes: int,
        cpu_millicores: int,
        memory_bytes: int,
    ) -> List[Dict[str, Any]]:
        """Return the list of quota checks for the needed amounts."""
        checks: List[Dict[str, Any]] = []
        if pvc_needed > 0:
            checks.append(
                {
                    "label": "PVC count",
                    "keys": ["persistentvolumeclaims"],
                    "kind": "count",
                    "needed": pvc_needed,
                    "format": lambda n: f"{n} PVCs",
                }
            )
        if storage_bytes > 0:
            keys = ["requests.storage"]
            if self.storage_class:
                keys.insert(0, storage_class_quota_key(self.storage_class))
            checks.append(
                {
                    "label": "storage",
                    "keys": keys,
                    "kind": "bytes",
                    "needed": storage_bytes,
                    "format": format_bytes_gib,
                }
            )
        if cpu_millicores > 0:
            for key in ("requests.cpu", "limits.cpu"):
                checks.append(
                    {
                        "label": key,
                        "keys": [key],
                        "kind": "cpu",
                        "needed": cpu_millicores,
                        "format": format_cpu_millicores,
                    }
                )
        if memory_bytes > 0:
            for key in ("requests.memory", "limits.memory"):
                checks.append(
                    {
                        "label": key,
                        "keys": [key],
                        "kind": "bytes",
                        "needed": memory_bytes,
                        "format": format_bytes_gib,
                    }
                )
        return checks

    def ensure_quota(
        self,
        pvc_needed: int = 0,
        storage_bytes: int = 0,
        cpu_millicores: int = 0,
        memory_bytes: int = 0,
    ) -> None:
        """Fail fast when the remaining quota cannot satisfy the estimates.

        Only the explicit keys are evaluated (PVC count, storage, CPU, memory);
        other hard entries are ignored. One error lists every shortfall.

        Raises:
            ProviderError: If any checked remaining quota is below the need.
        """
        if not any((pvc_needed, storage_bytes, cpu_millicores, memory_bytes)):
            return
        checks = self._checks(pvc_needed, storage_bytes, cpu_millicores, memory_bytes)

        statuses = self.collect_quota_statuses()
        if not statuses:
            logger.info(
                "No ResourceQuota found in %s; skipping the quota pre-check",
                self.namespace,
            )
            return

        shortfalls: List[str] = []
        for check in checks:
            fmt: Callable[[int], str] = check["format"]
            found = []
            for label, status in statuses:
                for key in check["keys"]:
                    remaining = self._remaining(status, key, check["kind"])
                    if remaining is not None:
                        found.append((label, key, remaining))
            if not found:
                logger.info("No %s quota found; skipping that check", check["label"])
                continue
            label, key, remaining = min(found, key=lambda item: item[2])
            logger.info(
                "%s quota check (%s): need %s, remaining %s (%s)",
                check["label"],
                key,
                fmt(check["needed"]),
                fmt(remaining),
                label,
            )
            if remaining < check["needed"]:
                shortfalls.append(
                    f"{check['label']} ({key}): need {fmt(check['needed'])}, "
                    f"only {fmt(remaining)} remaining under {label}"
                )

        if shortfalls:
            raise ProviderError(
                f"Insufficient quota in namespace {self.namespace}: "
                + "; ".join(shortfalls)
                + ". Reduce the node/volume count or sizing, or free "
                "resources, then retry."
            )
