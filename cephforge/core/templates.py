"""Class-based validators for versioned cephforge YAML templates.

Every template document uses a Kubernetes-style envelope::

    apiVersion: cephforge.io/v1alpha1
    kind: Topology | ClusterConfig
    metadata:
      name: <name>
      ...
    spec:
      ...

Subclasses of :class:`TemplateValidator` validate one ``(apiVersion, kind)``
pair, with one method per section/parameter so future kinds (for example
``TestSuite``) and API versions can be added by subclassing and registering
them in :data:`_VALIDATORS`.
"""

import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Type

from cephforge.core.exceptions import ValidationError

TOPOLOGY_API_VERSION_V1ALPHA1 = "cephforge.io/v1alpha1"
TOPOLOGY_KIND = "Topology"
CLUSTER_CONFIG_KIND = "ClusterConfig"

SUPPORTED_CLOUDS: Tuple[str, ...] = ("ibmc", "onecloud", "ocpvirt")
NODE_KEY_RE = re.compile(r"^node\d+$")


def _is_strict_int(value: Any) -> bool:
    """Return True for ``int`` values excluding ``bool``."""
    return isinstance(value, int) and not isinstance(value, bool)


class TemplateValidator:
    """Base validator for versioned cephforge YAML templates."""

    supported_api_version: str = TOPOLOGY_API_VERSION_V1ALPHA1
    expected_kind: str = ""

    def __init__(self, data: Any) -> None:
        self.data = data

    def validate(self) -> None:
        """Validate the full template document.

        Raises:
            ValidationError: On the first violation found.
        """
        mapping = self._require_mapping(self.data, "The template")
        self.validate_api_version(mapping)
        self.validate_kind(mapping)
        metadata = self.validate_metadata(mapping)
        self.validate_spec(mapping, metadata)

    def validate_api_version(self, doc: Mapping[str, Any]) -> str:
        """Validate ``apiVersion`` matches this validator's version."""
        api_version = doc.get("apiVersion")
        if api_version != self.supported_api_version:
            raise ValidationError(
                f"Unsupported apiVersion {api_version!r}; expected "
                f"{self.supported_api_version!r}."
            )
        return str(api_version)

    def validate_kind(self, doc: Mapping[str, Any]) -> str:
        """Validate ``kind`` matches this validator's kind."""
        kind = doc.get("kind")
        if kind != self.expected_kind:
            raise ValidationError(
                f"Unsupported kind {kind!r}; expected {self.expected_kind!r}."
            )
        return str(kind)

    def validate_metadata(self, doc: Mapping[str, Any]) -> Mapping[str, Any]:
        """Validate the common ``metadata`` section."""
        metadata = self._require_mapping(doc.get("metadata"), "metadata")
        self.validate_name(metadata)
        self.validate_description(metadata)
        self._validate_string_map(metadata, "labels", "metadata.labels")
        self._validate_string_map(metadata, "annotations", "metadata.annotations")
        return metadata

    def validate_name(self, metadata: Mapping[str, Any]) -> str:
        """Validate ``metadata.name``."""
        return self._require_non_empty_str(metadata.get("name"), "metadata.name")

    def validate_description(self, metadata: Mapping[str, Any]) -> Optional[str]:
        """Validate optional ``metadata.description``."""
        description = metadata.get("description")
        if description is None:
            return None
        if not isinstance(description, str):
            raise ValidationError("metadata.description must be a string.")
        return description

    def validate_spec(
        self, doc: Mapping[str, Any], metadata: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        """Validate the ``spec`` section (subclasses extend this)."""
        return self._require_mapping(doc.get("spec"), "spec")

    def _require_mapping(self, value: Any, label: str) -> Mapping[str, Any]:
        if not isinstance(value, Mapping):
            raise ValidationError(f"{label} must be a mapping.")
        return value

    def _require_non_empty_str(self, value: Any, label: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValidationError(f"{label} must be a non-empty string.")
        return value

    def _require_non_empty_list(self, value: Any, label: str) -> Sequence[Any]:
        if not isinstance(value, list) or not value:
            raise ValidationError(f"{label} must be a non-empty list.")
        return value

    def _validate_string_map(
        self, container: Mapping[str, Any], key: str, label: str
    ) -> Optional[Mapping[str, Any]]:
        if key not in container or container[key] is None:
            return None
        mapping = self._require_mapping(container[key], label)
        for item_key, item_val in mapping.items():
            if not isinstance(item_key, str) or not item_key.strip():
                raise ValidationError(f"{label} keys must be non-empty strings.")
            if not isinstance(item_val, str):
                raise ValidationError(f"{label}.{item_key} must be a string.")
        return mapping

    def _validate_positive_int(self, value: Any, label: str) -> int:
        if not _is_strict_int(value) or value < 1:
            raise ValidationError(f"{label} must be a positive integer.")
        return int(value)

    def _validate_non_negative_int(self, value: Any, label: str) -> int:
        if not _is_strict_int(value) or value < 0:
            raise ValidationError(f"{label} must be a non-negative integer.")
        return int(value)

    def _validate_role(self, value: Any, label: str) -> None:
        if value is None:
            return
        roles = value if isinstance(value, list) else [value]
        if not all(isinstance(item, str) and item.strip() for item in roles):
            raise ValidationError(
                f"{label} must be a non-empty string or a list of non-empty strings."
            )

    def _validate_unique_cluster_name(
        self,
        cluster: Mapping[str, Any],
        cluster_count: int,
        seen_names: List[str],
        where: str,
    ) -> None:
        name = cluster.get("name")
        if cluster_count > 1:
            if not isinstance(name, str) or not name.strip():
                raise ValidationError(
                    f"{where}: a multisite configuration needs a 'name' "
                    "for every cluster."
                )
            if name in seen_names:
                raise ValidationError(
                    f"{where}: cluster name '{name}' is used more than once."
                )
            seen_names.append(name)
        elif name is not None:
            if not isinstance(name, str) or not name.strip():
                raise ValidationError(f"{where}.name must be a non-empty string.")
            seen_names.append(name)


class TopologyValidator(TemplateValidator):
    """Validator for ``cephforge.io/v1alpha1`` ``Topology`` documents."""

    expected_kind = TOPOLOGY_KIND

    def validate_metadata(self, doc: Mapping[str, Any]) -> Mapping[str, Any]:
        """Validate ``metadata`` including optional ``providers``."""
        metadata = super().validate_metadata(doc)
        self.validate_providers(metadata)
        return metadata

    def validate_providers(self, metadata: Mapping[str, Any]) -> Optional[List[str]]:
        """Validate optional ``metadata.providers`` against known providers."""
        if "providers" not in metadata or metadata["providers"] is None:
            return None
        providers = self._require_non_empty_list(
            metadata["providers"], "metadata.providers"
        )
        result: List[str] = []
        for idx, item in enumerate(providers):
            name = self._require_non_empty_str(item, f"metadata.providers[{idx}]")
            if name not in SUPPORTED_CLOUDS:
                supported = ", ".join(SUPPORTED_CLOUDS)
                raise ValidationError(
                    f"metadata.providers[{idx}]: unsupported provider {name!r}. "
                    f"Supported providers are: {supported}."
                )
            result.append(name)
        return result

    def validate_provider_supported(self, provider: str) -> None:
        """Ensure ``provider`` is allowed by ``metadata.providers`` when set."""
        if not isinstance(self.data, Mapping):
            return
        metadata = self.data.get("metadata")
        if not isinstance(metadata, Mapping):
            return
        providers = self.validate_providers(metadata)
        if providers is not None and provider not in providers:
            allowed = ", ".join(providers)
            raise ValidationError(
                f"Provider {provider!r} is not supported by this topology "
                f"(metadata.providers: {allowed})."
            )

    def validate_spec(
        self, doc: Mapping[str, Any], metadata: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        """Validate ``spec.defaults`` and ``spec.ceph-cluster``."""
        spec = super().validate_spec(doc, metadata)
        self.validate_defaults(spec)
        self.validate_clusters(spec)
        return spec

    def validate_defaults(self, spec: Mapping[str, Any]) -> None:
        """Validate optional ``spec.defaults``."""
        if "defaults" not in spec or spec["defaults"] is None:
            return
        defaults = self._require_mapping(spec["defaults"], "spec.defaults")
        if "ttl-hours" in defaults and defaults["ttl-hours"] is not None:
            self._validate_positive_int(
                defaults["ttl-hours"], "spec.defaults.ttl-hours"
            )
        self._validate_string_map(defaults, "tags", "spec.defaults.tags")

    def validate_clusters(self, spec: Mapping[str, Any]) -> None:
        """Validate ``spec.ceph-cluster`` list."""
        clusters = self._require_non_empty_list(
            spec.get("ceph-cluster"), "spec.ceph-cluster"
        )
        seen_names: List[str] = []
        for idx, cluster in enumerate(clusters):
            where = f"spec.ceph-cluster[{idx}]"
            ceph_cluster = self._require_mapping(cluster, where)
            self._validate_unique_cluster_name(
                ceph_cluster, len(clusters), seen_names, where
            )
            self.validate_cluster_labels(ceph_cluster, where)
            self.validate_cluster_annotations(ceph_cluster, where)
            self.validate_cluster_ceph(ceph_cluster, where)
            self.validate_cluster_vm_conf(ceph_cluster, where)
            self.validate_cluster_nodes(ceph_cluster, where)

    def validate_cluster_labels(self, cluster: Mapping[str, Any], where: str) -> None:
        """Validate optional cluster ``labels``."""
        self._validate_string_map(cluster, "labels", f"{where}.labels")

    def validate_cluster_annotations(
        self, cluster: Mapping[str, Any], where: str
    ) -> None:
        """Validate optional cluster ``annotations``."""
        self._validate_string_map(cluster, "annotations", f"{where}.annotations")

    def validate_cluster_ceph(self, cluster: Mapping[str, Any], where: str) -> None:
        """Validate optional cluster ``ceph`` mapping."""
        if "ceph" in cluster and cluster["ceph"] is not None:
            self._require_mapping(cluster["ceph"], f"{where}.ceph")

    def validate_cluster_vm_conf(self, cluster: Mapping[str, Any], where: str) -> None:
        """Validate optional cluster ``vm-conf`` path string."""
        if "vm-conf" in cluster and cluster["vm-conf"] is not None:
            self._require_non_empty_str(cluster["vm-conf"], f"{where}.vm-conf")

    def validate_cluster_nodes(self, cluster: Mapping[str, Any], where: str) -> None:
        """Validate ``nodes`` mapping (``nodeN`` keys) of one cluster."""
        nodes = self._require_mapping(cluster.get("nodes"), f"{where}.nodes")
        if not nodes:
            raise ValidationError(f"{where}.nodes defines no nodes.")
        for node_key, node in nodes.items():
            node_where = f"{where}.nodes.{node_key}"
            if not isinstance(node_key, str) or not NODE_KEY_RE.match(node_key):
                raise ValidationError(
                    f"{node_where}: node key must match 'nodeN' (e.g. node1)."
                )
            node_map = self._require_mapping(node, node_where)
            self.validate_node_id(node_key, node_map, node_where)
            self.validate_node_role(node_map, node_where)
            self.validate_node_volumes(node_map, node_where)

    def validate_node_id(
        self, node_key: str, node: Mapping[str, Any], where: str
    ) -> None:
        """Reject explicit ``id`` overrides that differ from the ``nodeN`` key."""
        if "id" in node and node["id"] is not None and node["id"] != node_key:
            raise ValidationError(f"{where}.id must match its node key {node_key!r}.")

    def validate_node_role(self, node: Mapping[str, Any], where: str) -> None:
        """Validate optional node ``role``."""
        self._validate_role(node.get("role"), f"{where}.role")

    def validate_node_volumes(self, node: Mapping[str, Any], where: str) -> None:
        """Validate optional ``no-of-volumes`` and ``disk-size``."""
        for key in ("no-of-volumes", "disk-size"):
            if key in node and node[key] is not None:
                self._validate_non_negative_int(node[key], f"{where}.{key}")


class ClusterConfigValidator(TemplateValidator):
    """Validator for ``cephforge.io/v1alpha1`` ``ClusterConfig`` documents."""

    expected_kind = CLUSTER_CONFIG_KIND

    def validate_metadata(self, doc: Mapping[str, Any]) -> Mapping[str, Any]:
        """Validate ``metadata`` including ``run-id``, ``provider`` and ``env``."""
        metadata = super().validate_metadata(doc)
        self.validate_run_id(metadata)
        self.validate_provider(metadata)
        self.validate_env(metadata)
        return metadata

    def validate_run_id(self, metadata: Mapping[str, Any]) -> str:
        """Validate ``metadata.run-id``."""
        return self._require_non_empty_str(metadata.get("run-id"), "metadata.run-id")

    def validate_provider(self, metadata: Mapping[str, Any]) -> str:
        """Validate ``metadata.provider``."""
        provider = self._require_non_empty_str(
            metadata.get("provider"), "metadata.provider"
        )
        if provider not in SUPPORTED_CLOUDS:
            supported = ", ".join(SUPPORTED_CLOUDS)
            raise ValidationError(
                f"metadata.provider: unsupported provider {provider!r}. "
                f"Supported providers are: {supported}."
            )
        return provider

    def validate_env(self, metadata: Mapping[str, Any]) -> Optional[str]:
        """Validate optional ``metadata.env``."""
        env = metadata.get("env")
        if env is None:
            return None
        if not isinstance(env, str):
            raise ValidationError("metadata.env must be a string.")
        return env

    def validate_spec(
        self, doc: Mapping[str, Any], metadata: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        """Validate ``spec.ceph-cluster`` entries."""
        spec = super().validate_spec(doc, metadata)
        clusters = self._require_non_empty_list(
            spec.get("ceph-cluster"), "spec.ceph-cluster"
        )
        seen_names: List[str] = []
        for idx, cluster in enumerate(clusters):
            where = f"spec.ceph-cluster[{idx}]"
            ceph_cluster = self._require_mapping(cluster, where)
            self._validate_unique_cluster_name(
                ceph_cluster, len(clusters), seen_names, where
            )
            self.validate_cluster_networks(ceph_cluster, where)
            self.validate_cluster_nodes(ceph_cluster, where)
        return spec

    def validate_cluster_networks(self, cluster: Mapping[str, Any], where: str) -> None:
        """Validate ``networks.public`` non-empty list of strings."""
        networks = self._require_mapping(cluster.get("networks"), f"{where}.networks")
        public = self._require_non_empty_list(
            networks.get("public"), f"{where}.networks.public"
        )
        for idx, subnet in enumerate(public):
            self._require_non_empty_str(subnet, f"{where}.networks.public[{idx}]")

    def validate_cluster_nodes(self, cluster: Mapping[str, Any], where: str) -> None:
        """Validate ``nodes`` mapping (``nodeN`` keys) of one provisioned cluster."""
        nodes = self._require_mapping(cluster.get("nodes"), f"{where}.nodes")
        if not nodes:
            raise ValidationError(f"{where}.nodes defines no nodes.")
        for node_key, node in nodes.items():
            node_where = f"{where}.nodes.{node_key}"
            if not isinstance(node_key, str) or not NODE_KEY_RE.match(node_key):
                raise ValidationError(
                    f"{node_where}: node key must match 'nodeN' (e.g. node1)."
                )
            node_map = self._require_mapping(node, node_where)
            self._require_non_empty_str(
                node_map.get("hostname"), f"{node_where}.hostname"
            )
            self._require_non_empty_str(node_map.get("ip"), f"{node_where}.ip")
            self._validate_role(node_map.get("role"), f"{node_where}.role")
            self._require_non_empty_str(
                node_map.get("root-private-key"), f"{node_where}.root-private-key"
            )
            if "volumes" in node_map and node_map["volumes"] is not None:
                volumes = node_map["volumes"]
                if not isinstance(volumes, list) or not all(
                    isinstance(vol, str) and vol.strip() for vol in volumes
                ):
                    raise ValidationError(
                        f"{node_where}.volumes must be a list of non-empty strings."
                    )


_VALIDATORS: Dict[Tuple[str, str], Type[TemplateValidator]] = {
    (TOPOLOGY_API_VERSION_V1ALPHA1, TOPOLOGY_KIND): TopologyValidator,
    (TOPOLOGY_API_VERSION_V1ALPHA1, CLUSTER_CONFIG_KIND): ClusterConfigValidator,
}


def validate_template(
    data: Any, expected_kind: Optional[str] = None
) -> TemplateValidator:
    """Validate a versioned YAML template and return its validator instance.

    Args:
        data: Loaded YAML document.
        expected_kind: When set, require ``kind`` to match this value.

    Returns:
        The validator instance that validated ``data``.

    Raises:
        ValidationError: When the document, ``apiVersion``, ``kind`` or any
            field is missing or invalid.
    """
    if not isinstance(data, Mapping):
        raise ValidationError("The template must be a mapping.")
    api_version = data.get("apiVersion")
    kind = data.get("kind")
    if not isinstance(api_version, str) or not api_version:
        raise ValidationError("The template requires an 'apiVersion' string.")
    if not isinstance(kind, str) or not kind:
        raise ValidationError("The template requires a 'kind' string.")
    if expected_kind is not None and kind != expected_kind:
        raise ValidationError(f"Unsupported kind {kind!r}; expected {expected_kind!r}.")
    validator_cls = _VALIDATORS.get((api_version, kind))
    if validator_cls is None:
        supported = ", ".join(f"{ver}/{k}" for ver, k in sorted(_VALIDATORS))
        raise ValidationError(
            f"Unsupported template {api_version!r} kind {kind!r}. "
            f"Supported templates: {supported}."
        )
    validator = validator_cls(data)
    validator.validate()
    return validator
