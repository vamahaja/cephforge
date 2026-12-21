"""Kubernetes / KubeVirt / CDI resource names, sizes and manifest builders.

:class:`ResourceBuilder` turns the resolved configuration into the bodies the
provider sends to the API: standalone blank ``DataVolume`` objects, the
``VirtualMachine`` (with its root ``DataVolume`` template) and the cloud-init
``Secret``. The module level helpers are pure functions so they can be tested
without a cluster.
"""

import re
from typing import Any, Dict, List, Optional

from kubernetes import client

from cephforge.core.exceptions import ValidationError
from cephforge.providers.ocpvirt.config import (
    DATASOURCE_PREFIX,
    DEFAULT_SECURE_BOOT,
    OcpVirtConfig,
    validate_datasource_url,
    validate_image_reference,
)

KUBEVIRT_GROUP = "kubevirt.io"
KUBEVIRT_VERSION = "v1"
CDI_GROUP = "cdi.kubevirt.io"
CDI_VERSION = "v1beta1"
INSTANCETYPE_GROUP = "instancetype.kubevirt.io"
INSTANCETYPE_VERSION = "v1beta1"
INSTANCETYPE_KIND = "VirtualMachineClusterInstancetype"
INSTANCETYPE_PLURAL = "virtualmachineclusterinstancetypes"

# Extra guest sizing charged for the virt-launcher overhead (custom sizing).
RESOURCE_CPU_BUMP = 1
RESOURCE_MEMORY_BUMP_GI = 2

APP_LABEL = "cephforge"
DEFAULT_DATA_DISK_SIZE = "15Gi"

_MEMORY_PARTS_RE = re.compile(r"(\d+)(Ti|Gi|Mi|T|G|M)")
_SIZE_SUFFIXES = ("Gi", "G", "Mi", "M", "Ti")


def sanitize_k8s_name(name: str) -> str:
    """Return a DNS-1123 compatible resource name (lowercase, hyphens, <= 63)."""
    sanitized = str(name).lower().replace("_", "-").replace(".", "-")
    sanitized = re.sub(r"[^a-z0-9-]", "-", sanitized)
    sanitized = re.sub(r"-+", "-", sanitized).strip("-")
    return sanitized[:63].rstrip("-") or "ceph-vm"


def disk_size_str(size_gib: Any, default: str = "40Gi") -> str:
    """Return a Kubernetes quantity string for a disk size given in GiB."""
    if size_gib is None or size_gib == "" or isinstance(size_gib, bool):
        return default
    if isinstance(size_gib, str) and re.fullmatch(
        rf"[1-9][0-9]*({'|'.join(_SIZE_SUFFIXES)})", size_gib
    ):
        return size_gib
    try:
        value = int(size_gib)
    except (TypeError, ValueError):
        return default
    return f"{value}Gi" if value > 0 else default


def memory_gib(memory: str) -> int:
    """Convert a memory quantity (``16Gi``, ``2T``, ``8192Mi``) to whole GiB."""
    match = _MEMORY_PARTS_RE.fullmatch(str(memory))
    if not match:
        raise ValidationError(
            "Invalid ocpvirt_memory; expected a Kubernetes quantity (e.g. 16Gi)."
        )
    amount, unit = int(match.group(1)), match.group(2)
    if unit in ("Ti", "T"):
        return amount * 1024
    if unit in ("Mi", "M"):
        if amount % 1024:
            raise ValidationError(
                "Invalid ocpvirt_memory; Mi/M values must be a multiple of 1024."
            )
        return amount // 1024
    return amount


def domain_resources(cpu: int, memory: str) -> Dict[str, Any]:
    """Return ``domain.resources`` for custom sizing (guest + launcher bump)."""
    cpu_req = int(cpu) + RESOURCE_CPU_BUMP
    mem_req = f"{memory_gib(memory) + RESOURCE_MEMORY_BUMP_GI}Gi"
    return {
        "requests": {"cpu": cpu_req, "memory": mem_req},
        "limits": {"cpu": cpu_req, "memory": mem_req},
    }


def cloudinit_secret_name(vm_name: str) -> str:
    """Return the cloud-init Secret name of a VM (DNS-1123, <= 63 characters)."""
    return f"{vm_name}-cloudinit"[:63].rstrip("-")


def non_root_datavolume_names(node_name: str, no_of_volumes: int) -> List[str]:
    """Return the blank DataVolume names for the non-root disks of a VM."""
    vm_name = sanitize_k8s_name(node_name)
    return [f"{vm_name}-vol-{idx}" for idx in range(int(no_of_volumes or 0))]


def image_source(image_name: str) -> Dict[str, Any]:
    """Build a CDI DataVolume source from a resolved image name.

    * ``datasource://<namespace>/<name>`` -> ``sourceRef`` (DataSource clone);
    * ``https://...`` -> HTTP import (plain ``http://`` is rejected);
    * ``docker://...`` or a bare registry reference -> registry import.

    Raises:
        ValidationError: If the name is empty, malformed or uses an unsafe URL.
    """
    image = str(image_name or "").strip()
    if not image:
        raise ValidationError("image-name is required for OCP Virt provisioning.")

    if image.startswith(DATASOURCE_PREFIX):
        full = validate_datasource_url(image, "image-name")
        namespace, name = full[len(DATASOURCE_PREFIX) :].split("/", 1)
        return {
            "_sourceRef": {"kind": "DataSource", "name": name, "namespace": namespace}
        }
    if image.startswith("https://"):
        if re.search(r"\s", image) or "@" in image.split("/", 3)[2]:
            raise ValidationError("image-name is not a valid https URL.")
        return {"http": {"url": image}}
    if image.startswith("http://"):
        raise ValidationError("image-name must use https:// (plain http is rejected).")
    if image.startswith("docker://"):
        validate_image_reference(image[len("docker://") :])
        return {"registry": {"url": image}}
    if "://" in image:
        raise ValidationError("image-name uses an unsupported URL scheme.")
    validate_image_reference(image)
    return {"registry": {"url": f"docker://{image}"}}


def build_datavolume_spec(
    name: str,
    storage_class: str,
    size: str,
    source: Optional[Dict[str, Any]] = None,
    access_modes: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Build a DataVolume template (``metadata`` + ``spec``).

    Without ``source`` a blank volume is described.
    """
    spec: Dict[str, Any] = {
        "storage": {
            "accessModes": list(access_modes or ["ReadWriteOnce"]),
            "resources": {"requests": {"storage": size}},
            "storageClassName": storage_class,
        }
    }
    if source:
        if "_sourceRef" in source:
            spec["sourceRef"] = source["_sourceRef"]
        else:
            spec["source"] = source
    else:
        spec["source"] = {"blank": {}}
    return {"metadata": {"name": name}, "spec": spec}


class ResourceBuilder:
    """Build API bodies for one namespace configuration."""

    def __init__(self, config: OcpVirtConfig) -> None:
        self.config = config

    def blank_datavolume(self, name: str, size_gib: Any) -> Dict[str, Any]:
        """Return the body of a standalone blank, pre-created DataVolume."""
        template = build_datavolume_spec(
            name=name,
            storage_class=self.config.storage_class,
            size=disk_size_str(size_gib, default=DEFAULT_DATA_DISK_SIZE),
            source=None,
            access_modes=self.config.access_modes,
        )
        return {
            "apiVersion": f"{CDI_GROUP}/{CDI_VERSION}",
            "kind": "DataVolume",
            "metadata": {
                "name": name,
                "namespace": self.config.namespace,
                "labels": {"app": APP_LABEL, f"{APP_LABEL}/precreated-volume": "true"},
            },
            "spec": template["spec"],
        }

    def cloudinit_secret(self, secret_name: str, cloud_data: str) -> client.V1Secret:
        """Return the Secret holding the cloud-init user data.

        A Secret avoids the 2048 byte cap of inline ``userData``. The content
        is never logged.
        """
        return client.V1Secret(
            api_version="v1",
            kind="Secret",
            metadata=client.V1ObjectMeta(
                name=secret_name,
                namespace=self.config.namespace,
                labels={"app": APP_LABEL, f"{APP_LABEL}/cloudinit": "true"},
            ),
            type="Opaque",
            string_data={"userdata": cloud_data or "#cloud-config\n"},
        )

    def virtual_machine(
        self,
        node_name: str,
        image_name: str,
        precreated_volume_names: List[str],
        *,
        cloudinit_secret: str,
        instancetype: str = "",
        cpu: Optional[int] = None,
        memory: Optional[str] = None,
        secure_boot: bool = DEFAULT_SECURE_BOOT,
    ) -> Dict[str, Any]:
        """Build the KubeVirt ``VirtualMachine`` body.

        Sizing comes from ``instancetype`` (a cluster instance type) or from
        explicit ``cpu`` + ``memory`` (inline domain sizing); the two are
        mutually exclusive. Non-root disks must be pre-created and are only
        referenced here (``precreated_volume_names``; ``[]`` for none).

        Raises:
            ValidationError: On an invalid sizing combination or image name.
        """
        has_custom = cpu is not None or memory is not None
        if instancetype and has_custom:
            raise ValidationError("instancetype is mutually exclusive with cpu/memory.")
        if not instancetype and not has_custom:
            raise ValidationError(
                "Either an instance type (ocpvirt_profile) or both cpu and "
                "memory (ocpvirt_cpu, ocpvirt_memory) are required."
            )
        if has_custom and (cpu is None or memory is None):
            raise ValidationError(
                "Both cpu and memory are required for custom OCP Virt sizing."
            )
        if not isinstance(precreated_volume_names, list):
            raise ValidationError("precreated_volume_names must be a list.")

        cfg = self.config
        vm_name = sanitize_k8s_name(node_name)
        root_dv = f"{vm_name}-root"

        disks: List[Dict[str, Any]] = [
            {"name": "rootdisk", "disk": {"bus": "virtio"}},
            {"name": "cloudinitdisk", "disk": {"bus": "virtio"}},
        ]
        volumes: List[Dict[str, Any]] = [
            {"name": "rootdisk", "dataVolume": {"name": root_dv}},
            {
                "name": "cloudinitdisk",
                "cloudInitNoCloud": {"secretRef": {"name": cloudinit_secret}},
            },
        ]
        for idx, vol_name in enumerate(precreated_volume_names):
            disk_name = f"disk-{idx}"
            disks.append({"name": disk_name, "disk": {"bus": "virtio"}})
            volumes.append({"name": disk_name, "dataVolume": {"name": vol_name}})

        if not cfg.network or cfg.network == "default":
            interfaces = [{"name": "default", "masquerade": {}}]
            networks = [{"name": "default", "pod": {}}]
        else:
            interfaces = [{"name": "default", "bridge": {}}]
            networks = [{"name": "default", "multus": {"networkName": cfg.network}}]

        domain: Dict[str, Any] = {
            "devices": {"disks": disks, "interfaces": interfaces, "rng": {}},
            "features": {"smm": {"enabled": True}},
            "firmware": {"bootloader": {"efi": {"secureBoot": bool(secure_boot)}}},
        }
        if has_custom:
            assert cpu is not None and memory is not None  # noqa: S101
            domain["cpu"] = {"cores": int(cpu)}
            domain["memory"] = {"guest": memory}
            domain["resources"] = domain_resources(int(cpu), memory)

        vm_spec: Dict[str, Any] = {
            "running": True,
            "dataVolumeTemplates": [
                build_datavolume_spec(
                    name=root_dv,
                    storage_class=cfg.storage_class,
                    size=disk_size_str(cfg.root_disk_size),
                    source=image_source(image_name),
                    access_modes=cfg.access_modes,
                )
            ],
            "template": {
                "metadata": {
                    "labels": {"kubevirt.io/domain": vm_name, "app": APP_LABEL}
                },
                "spec": {"domain": domain, "networks": networks, "volumes": volumes},
            },
        }
        if instancetype:
            vm_spec["instancetype"] = {
                "kind": INSTANCETYPE_KIND,
                "name": instancetype,
            }

        return {
            "apiVersion": f"{KUBEVIRT_GROUP}/{KUBEVIRT_VERSION}",
            "kind": "VirtualMachine",
            "metadata": {
                "name": vm_name,
                "namespace": cfg.namespace,
                "labels": {"app": APP_LABEL, f"{APP_LABEL}/node-name": vm_name},
            },
            "spec": vm_spec,
        }


def datavolume_names_from_vm(vm: Optional[Dict[str, Any]]) -> List[str]:
    """Return every DataVolume name a VirtualMachine spec references."""
    if not vm:
        return []
    names: List[str] = []
    seen = set()
    spec = vm.get("spec") or {}
    for template in spec.get("dataVolumeTemplates") or []:
        name = (template.get("metadata") or {}).get("name")
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    template_spec = (spec.get("template") or {}).get("spec") or {}
    for volume in template_spec.get("volumes") or []:
        name = (volume.get("dataVolume") or {}).get("name")
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    return names
