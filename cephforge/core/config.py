"""YAML loading, topology/OS configuration validation and preparation.

Everything here works on plain data (dicts, paths) and raises
:class:`~cephforge.core.exceptions.ValidationError` on bad input. Error messages
name the offending option, file or node but never include file contents, so
credentials and keys cannot leak through them. Only ``yaml.safe_load`` is used.
"""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import yaml

from cephforge.core.exceptions import ValidationError
from cephforge.core.logger import get_logger

DEFAULT_CONFIG_FILE = "~/.cephforge.yaml"
ENV_CONFIG_VAR = "CEPHFORGE_CONFIG"
SUPPORTED_CLOUDS = ("ibmc", "onecloud", "ocpvirt")
REPO_MODES = ("auto", "cdn", "stage", "local")

_CUSTOM_CONFIG_RE = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9_.-]*)=(.*)$", re.DOTALL)
_NODE_KEY_RE = re.compile(r"^node\d+$")
_TRUE_VALUES = ("true", "1", "yes")
_FALSE_VALUES = ("false", "0", "no")


def parse_bool_flag(value: Any, option: str = "") -> bool:
    """Parse ``yes|no|0|1|true|false`` (case-insensitive) into a boolean.

    Raises:
        ValidationError: When ``value`` is not one of the accepted spellings.
    """
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    prefix = f"{option}: " if option else ""
    raise ValidationError(f"{prefix}expected one of yes, no, 0, 1, true or false.")


@dataclass(frozen=True)
class PrereqInputs:
    """Validated prerequisite installation options for ``provision up``."""

    repo_mode: str = "auto"
    os_upgrade: bool = True
    enable_fips: bool = False
    enable_firewall: bool = False


@dataclass(frozen=True)
class RunInputs:
    """Validated command line inputs; paths are absolute and expanded."""

    provider: str
    topology: Path
    env: str
    config: Optional[Path] = None
    credentials: Optional[Path] = None
    os_conf: Optional[Path] = None
    output_cluster_conf: Optional[Path] = None
    image: Optional[str] = None
    run_id: Optional[str] = None
    ssh_private_key: Optional[Path] = None
    ssh_pub_key: Optional[Path] = None
    custom_config: Dict[str, str] = field(default_factory=dict)
    use_ipv6: bool = False
    strict_host_key_checking: bool = False
    prereq: Optional[PrereqInputs] = None


def provider_conf_dir(provider: str) -> Path:
    """Return the directory of the ``<name>.yaml`` files of ``provider``.

    In a source checkout this is ``conf/providers/<provider>`` in the repository
    root; in an installed wheel it is the copy packaged as
    ``cephforge/conf/providers/<provider>``.
    """
    package_dir = Path(__file__).resolve().parents[1]
    checkout = package_dir.parent / "conf" / "providers" / provider
    if checkout.is_dir():
        return checkout
    return package_dir / "conf" / "providers" / provider


def expand_path(value: Any) -> Path:
    """Return ``value`` as a Path with a leading ``~`` expanded.

    Unlike ``Path.expanduser`` this never raises for unknown users (``~foo``);
    the path is left unchanged and fails the later existence check.
    """
    return Path(os.path.expanduser(str(value)))


def parse_custom_config(items: Optional[List[str]]) -> Dict[str, str]:
    """Parse ``KEY=VALUE`` strings into a dict (the last duplicate wins).

    Raises:
        ValidationError: If an item is not ``KEY=VALUE`` with a key made of
            letters, digits, ``_``, ``.`` or ``-``. The value is not echoed.
    """
    result: Dict[str, str] = {}
    for item in items or []:
        match = _CUSTOM_CONFIG_RE.match(item)
        if not match:
            raise ValidationError(
                "--custom-config expects KEY=VALUE where KEY contains only "
                "letters, digits, '_', '.' or '-'."
            )
        result[match.group(1)] = match.group(2)
    return result


def resolve_use_ipv6(custom_config: Mapping[str, str]) -> bool:
    """Return True when ``--custom-config use_ipv6=true|1|yes`` was given."""
    return str(custom_config.get("use_ipv6", "")).lower() in _TRUE_VALUES


def load_yaml_file(path: Any, label: str = "file") -> Any:
    """Load a YAML file with ``yaml.safe_load``.

    Args:
        path: File to read (``~`` is expanded).
        label: Option name used in error messages, e.g. ``--topology``.

    Raises:
        ValidationError: If the file cannot be read or parsed. The parser
            message is not included because it may quote file content.
    """
    file_path = expand_path(path)
    try:
        with open(file_path, "r", encoding="utf-8") as stream:
            return yaml.safe_load(stream)
    except OSError as exc:
        get_logger("config").debug("Cannot read %s", file_path, exc_info=True)
        raise ValidationError(f"Unable to read the file provided to {label}.") from exc
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        get_logger("config").debug("Cannot parse %s", file_path, exc_info=True)
        raise ValidationError(
            f"The file provided to {label} is not valid UTF-8 YAML."
        ) from exc


def load_yaml_mapping(path: Any, label: str = "file") -> Dict[str, Any]:
    """Load a YAML file whose top level must be a mapping (empty gives ``{}``)."""
    content = load_yaml_file(path, label)
    if content is None:
        return {}
    if not isinstance(content, dict):
        raise ValidationError(f"The file provided to {label} must contain a mapping.")
    return content


def deep_merge(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> Dict[str, Any]:
    """Return a new dict with ``overlay`` recursively merged over ``base``.

    Nested mappings are merged key by key; any other overlay value (including
    lists) replaces the base value. Neither input is modified.
    """
    merged: Dict[str, Any] = dict(base)
    for key, value in overlay.items():
        current = merged.get(key)
        if isinstance(current, Mapping) and isinstance(value, Mapping):
            merged[key] = deep_merge(current, value)
        else:
            merged[key] = value
    return merged


def resolve_config_path(
    config: Optional[Any],
    environ: Optional[Mapping[str, str]] = None,
    default_file: Optional[Path] = None,
) -> Optional[Path]:
    """Return the base configuration file, or None when there is none.

    Precedence: ``--config``, the ``CEPHFORGE_CONFIG`` environment variable,
    then ``~/.cephforge.yaml`` (or ``default_file``) when it exists.

    Raises:
        ValidationError: If ``--config`` or ``CEPHFORGE_CONFIG`` names a path
            that is not an existing file.
    """
    env = os.environ if environ is None else environ
    if config is not None:
        path = expand_path(config)
        if not path.is_file():
            raise ValidationError("--config: the file does not exist.")
        return path
    env_value = env.get(ENV_CONFIG_VAR)
    if env_value:
        path = expand_path(env_value)
        if not path.is_file():
            raise ValidationError(
                f"{ENV_CONFIG_VAR}: the file does not exist or is not a file."
            )
        return path
    default = default_file or expand_path(DEFAULT_CONFIG_FILE)
    return default if default.is_file() else None


def resolve_merged_config(
    config_path: Optional[Any] = None,
    credentials_path: Optional[Any] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Load the base configuration and overlay the credentials file on it."""
    merged: Dict[str, Any] = {}
    resolved = resolve_config_path(config_path, environ)
    if resolved is not None:
        merged = load_yaml_mapping(resolved, "--config")
    if credentials_path is not None:
        merged = deep_merge(
            merged, load_yaml_mapping(credentials_path, "--credentials")
        )
    return merged


def _node_entries(ceph_cluster: Mapping[str, Any], cluster_idx: int) -> Dict[str, Any]:
    """Return ``{node id: node dict}`` for one ``ceph-cluster`` section."""
    where = f"globals[{cluster_idx}]"
    nodes = ceph_cluster.get("nodes")
    if "nodes" in ceph_cluster and not isinstance(nodes, list):
        raise ValidationError(f"{where}: 'nodes' must be a list.")
    entries: Dict[str, Any] = {}
    seen_duplicates: List[str] = []

    def add(node_id: Any, node: Any, source: str) -> None:
        if not isinstance(node, dict):
            raise ValidationError(f"{where}: {source} must be a mapping.")
        key = str(node_id)
        if key in entries:
            seen_duplicates.append(key)
        entries[key] = node

    if nodes:
        for idx, node in enumerate(nodes):
            node_id = node.get("id") if isinstance(node, dict) else None
            add(node_id or f"node{idx + 1}", node, f"nodes[{idx}]")
    else:
        node_keys = [
            key
            for key in ceph_cluster
            if isinstance(key, str) and _NODE_KEY_RE.match(key)
        ]
        for key in sorted(node_keys):
            node = ceph_cluster[key]
            add(
                (node.get("id") if isinstance(node, dict) else None) or key,
                node,
                key,
            )

    if seen_duplicates:
        raise ValidationError(
            f"{where}: nodes do not have unique ids ({', '.join(seen_duplicates)}). "
            "Set a unique 'id' for each node; ids must not collide with the "
            "generated node1, node2, ... names."
        )
    if not entries:
        raise ValidationError(f"{where}: the ceph-cluster section defines no nodes.")
    return entries


def validate_conf(conf: Any) -> None:
    """Validate the cluster configuration (``--topology``).

    Rules:
        * ``globals`` is a non-empty list of mappings, each with a
          ``ceph-cluster`` mapping.
        * A cluster defines nodes either as ``nodeN`` keys or as a ``nodes``
          list; every node is a mapping and has a unique id (``id`` if given,
          otherwise ``nodeN`` / ``node<index+1>``).
        * ``role`` of a node, when present, is a string or a list of strings.
        * A multisite configuration (more than one entry in ``globals``) gives
          every cluster a unique, non-empty string ``name``.

    Raises:
        ValidationError: On the first violation found.
    """
    if not isinstance(conf, dict):
        raise ValidationError("The cluster configuration must be a mapping.")
    clusters = conf.get("globals")
    if not isinstance(clusters, list) or not clusters:
        raise ValidationError("The cluster configuration needs a 'globals' list.")

    seen_names: List[str] = []
    for idx, cluster in enumerate(clusters):
        ceph_cluster = (
            cluster.get("ceph-cluster") if isinstance(cluster, dict) else None
        )
        if not isinstance(ceph_cluster, dict):
            raise ValidationError(f"globals[{idx}] needs a 'ceph-cluster' mapping.")
        if len(clusters) > 1:
            name = ceph_cluster.get("name")
            if not isinstance(name, str) or not name:
                raise ValidationError(
                    f"globals[{idx}]: a multisite configuration needs a 'name' "
                    "for every cluster."
                )
            if name in seen_names:
                raise ValidationError(
                    f"globals[{idx}]: cluster name '{name}' is used more than once."
                )
            seen_names.append(name)
        entries = _node_entries(ceph_cluster, idx)
        for node_id, node in entries.items():
            role = node.get("role")
            if role is None:
                continue
            roles = role if isinstance(role, list) else [role]
            if not all(isinstance(item, str) for item in roles):
                raise ValidationError(
                    f"globals[{idx}]: role of node '{node_id}' must be a string "
                    "or a list of strings."
                )
        get_logger("config").info(
            "Cluster %s: %d node(s) validated",
            ceph_cluster.get("name", "ceph"),
            len(entries),
        )


def validate_vm_conf(
    vm_conf: Any, cloud_type: str, validate_image: bool = True
) -> None:
    """Validate the OS configuration (``--os-conf``) independently of the provider.

    Rules:
        * The VM configuration is a non-empty mapping with an ``instance`` mapping.
        * ``instance.create`` is a non-empty mapping.
        * ``instance.setup``, when present, is a string holding a YAML
          cloud-config mapping (the cloud-init user data).
        * ``image-name`` (all clouds but onecloud) is a string or a mapping
          by cloud name; ``image_id`` / ``imageID`` (onecloud) is a number.

    Providers check the values they use; this catches a wrong shape early.
    ``validate_image=False`` skips the image rules, for an OS configuration
    whose image is replaced by ``--image``.

    Raises:
        ValidationError: On the first violation found. Messages never
            include VM configuration content.
    """
    if not isinstance(vm_conf, dict) or not vm_conf:
        raise ValidationError("The VM configuration must be a non-empty mapping.")
    instance = vm_conf.get("instance")
    if not isinstance(instance, dict):
        raise ValidationError(
            "The VM configuration does not have the instance section."
        )
    create = instance.get("create")
    if not isinstance(create, dict) or not create:
        raise ValidationError(
            "The VM configuration does not have the instance create section."
        )

    setup = instance.get("setup")
    if setup is not None:
        if not isinstance(setup, str):
            raise ValidationError(
                "The VM configuration instance setup must be a string."
            )
        try:
            cloud_config = yaml.safe_load(setup)
        except yaml.YAMLError as exc:
            raise ValidationError(
                "The VM configuration instance setup is not valid YAML."
            ) from exc
        if cloud_config is not None and not isinstance(cloud_config, dict):
            raise ValidationError(
                "The VM configuration instance setup is not a valid cloud-config."
            )

    if not validate_image:
        return

    if cloud_type == "onecloud":
        for key in ("image_id", "imageID"):
            value = create.get(key)
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, (int, str))
                or not re.fullmatch(r"[0-9]+", str(value))
            ):
                raise ValidationError(
                    f"The VM configuration {key} must be a numeric id."
                )
        return

    image_name = create.get("image-name")
    if image_name is not None and not isinstance(image_name, (str, dict)):
        raise ValidationError(
            "The VM configuration image-name must be a string or map a cloud "
            "name to an image."
        )
    if isinstance(image_name, dict) and cloud_type not in image_name:
        raise ValidationError(
            f"The VM configuration image-name has no image for {cloud_type}."
        )


def apply_image(vm_conf: Dict[str, Any], cloud_type: str, image: str) -> None:
    """Override the image of a VM configuration in place.

    onecloud selects the image by numeric id (``imageID`` would take
    precedence over ``image_id`` and is removed); the other clouds use
    ``image-name``.

    Raises:
        ValidationError: If the VM configuration has no ``instance.create`` section
            or a non-numeric or non-positive image is given for onecloud.
    """
    create = (vm_conf.get("instance") or {}).get("create")
    if not isinstance(create, dict) or not create:
        raise ValidationError(
            "The VM configuration does not have the instance create section."
        )

    if cloud_type == "onecloud":
        if not re.fullmatch(r"[0-9]+", str(image)) or int(image) < 1:
            raise ValidationError(
                "onecloud requires --image to be a positive numeric image id."
            )
        create.pop("imageID", None)
        create["image_id"] = int(image)
        return

    create["image-name"] = image


def configure_ssh_user(vm_conf: Dict[str, Any], pub_key: str) -> None:
    """Authorize ``pub_key`` for cephuser and root in the cloud-init setup.

    The framework connects as cephuser and, for privileged operations, as
    root, so the key is authorized for both. A missing cephuser entry is
    created with its primary group and passwordless sudo. The operation is
    idempotent.

    Raises:
        ValidationError: If ``instance.setup`` is not a valid cloud-config.
    """
    instance = vm_conf.setdefault("instance", {})

    try:
        cloud_config = yaml.safe_load(instance.get("setup") or "") or {}
    except yaml.YAMLError as exc:
        raise ValidationError(
            "The VM configuration instance setup is not valid YAML."
        ) from exc
    if not isinstance(cloud_config, dict):
        raise ValidationError(
            "The VM configuration instance setup is not a valid cloud-config."
        )

    groups = cloud_config.get("groups") or []
    if "cephuser" not in groups:
        groups.append("cephuser")
    cloud_config["groups"] = groups

    users = cloud_config.get("users") or []

    def user_entry(name: str, defaults: Dict[str, Any]) -> Dict[str, Any]:
        for user in users:
            if isinstance(user, dict) and user.get("name") == name:
                return user
        entry = {"name": name, **defaults}
        users.append(entry)
        return entry

    for name, defaults in (
        (
            "cephuser",
            {
                "primary-group": "cephuser",
                "sudo": "ALL=(ALL) NOPASSWD:ALL",
                "shell": "/bin/bash",
            },
        ),
        ("root", {}),
    ):
        keys = user_entry(name, defaults).setdefault("ssh-authorized-keys", [])
        if pub_key not in keys:
            keys.append(pub_key)

    cloud_config["users"] = users
    cloud_config["disable_root"] = False

    content = yaml.safe_dump(cloud_config, sort_keys=False, default_flow_style=False)
    instance["setup"] = f"#cloud-config\n{content}"


def resolve_ssh_pub_key_path(
    ssh_private_key: Optional[Any], ssh_pub_key: Optional[Any]
) -> Path:
    """Validate the SSH key inputs and return the public key path.

    The public key defaults to ``<private key>.pub``.

    Raises:
        ValidationError: If a file is missing or no public key can be located.
    """
    if ssh_private_key and not expand_path(ssh_private_key).is_file():
        raise ValidationError("The file provided to --ssh-private-key does not exist.")

    if ssh_pub_key:
        pub_path = expand_path(ssh_pub_key)
        if not pub_path.is_file():
            raise ValidationError("The file provided to --ssh-pub-key does not exist.")
        return pub_path

    if not ssh_private_key:
        raise ValidationError("Provide --ssh-pub-key or --ssh-private-key.")

    pub_path = Path(f"{expand_path(ssh_private_key)}.pub")
    if not pub_path.is_file():
        raise ValidationError(
            "Unable to locate the public key. Provide it using --ssh-pub-key or "
            "place it alongside the private key as <private-key>.pub"
        )
    return pub_path


def read_ssh_pub_key(ssh_private_key: Optional[Any], ssh_pub_key: Optional[Any]) -> str:
    """Return the single-line public key content to authorize on the systems.

    Raises:
        ValidationError: If the key cannot be located or read, is empty, spans
            several lines or looks like a private key. The content is never
            included in the message.
    """
    pub_path = resolve_ssh_pub_key_path(ssh_private_key, ssh_pub_key)
    try:
        content = pub_path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise ValidationError("Unable to read the public key file.") from exc

    if not content:
        raise ValidationError("The public key file is empty.")
    if "PRIVATE KEY" in content:
        raise ValidationError("The file provided as public key contains a private key.")
    if "\n" in content or "\r" in content or len(content.split()) < 2:
        raise ValidationError("The public key file must hold a single public key line.")
    return content


def _write_private_yaml(path: Path, data: Mapping[str, Any]) -> None:
    """Write YAML to ``path`` with mode 0600 (VM configurations can contain keys)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            fd = -1
            yaml.safe_dump(data, stream, sort_keys=False)
    finally:
        if fd != -1:
            os.close(fd)


def prepare_vm_confs(
    conf: Dict[str, Any],
    vm_conf: Dict[str, Any],
    cloud_type: str,
    image: Optional[str],
    ssh_pub_key: Optional[str],
    run_dir: Any,
) -> List[Path]:
    """Apply the ``--image`` and SSH key overrides to the VM configurations.

    The top level VM configuration is updated in memory. VM configurations referenced by
    clusters (``ceph-cluster.vm-conf``) are read again by node creation, so
    their updated copy is written to ``run_dir`` (mode 0600; the original file
    is untouched) and the reference in ``conf`` is switched to the copy.

    Returns:
        Paths of the VM configuration copies written.

    Raises:
        ValidationError: If a VM configuration cannot be loaded or updated, or the
            copy cannot be written.
    """
    if image:
        apply_image(vm_conf, cloud_type, image)
    if ssh_pub_key:
        configure_ssh_user(vm_conf, ssh_pub_key)
    if not (image or ssh_pub_key):
        return []

    logger = get_logger("config")
    written: List[Path] = []
    for index, cluster in enumerate(conf.get("globals") or []):
        ceph_cluster = cluster.get("ceph-cluster") or {}
        vm_conf_path = ceph_cluster.get("vm-conf")
        if not vm_conf_path:
            continue

        cluster_vm_conf = load_yaml_mapping(
            vm_conf_path, f"the VM configuration of globals[{index}]"
        )
        if image:
            apply_image(cluster_vm_conf, cloud_type, image)
        if ssh_pub_key:
            configure_ssh_user(cluster_vm_conf, ssh_pub_key)

        updated = Path(run_dir) / f"vm-conf-{index}-{Path(str(vm_conf_path)).name}"
        try:
            _write_private_yaml(updated, cluster_vm_conf)
        except OSError as exc:
            raise ValidationError(
                "Unable to write the updated cluster VM configuration."
            ) from exc

        ceph_cluster["vm-conf"] = str(updated)
        written.append(updated)
        logger.info("Updated cluster VM configuration: %s", updated)
    return written


@dataclass
class PreparedRun:
    """Loaded and validated run data handed to the provisioner."""

    topology: Dict[str, Any]
    os_conf: Dict[str, Any]
    credentials: Dict[str, Any]
    ssh_pub_key: Optional[str]


def prepare_run(inputs: RunInputs, run_dir: Path) -> PreparedRun:
    """Load the YAML inputs, validate them and prepare the OS configurations.

    The base configuration and credentials are only checked to be YAML
    mappings and merged here; their content is interpreted by the provider.
    The image and SSH key overrides
    are applied to the OS configurations (copies are written to ``run_dir``).
    """
    logger = get_logger("cli")
    ssh_pub_key = None
    if inputs.ssh_pub_key:
        ssh_pub_key = read_ssh_pub_key(inputs.ssh_private_key, inputs.ssh_pub_key)

    topology = load_yaml_mapping(inputs.topology, "--topology")
    os_conf = load_yaml_mapping(inputs.os_conf, "--os-conf")
    credentials = resolve_merged_config(inputs.config, inputs.credentials)

    logger.info(
        "Provider: %s, topology: %s, OS configuration: %s, env: %s",
        inputs.provider,
        inputs.topology,
        inputs.os_conf,
        inputs.env,
    )
    if inputs.custom_config:
        logger.info("Custom config keys: %s", ", ".join(sorted(inputs.custom_config)))

    validate_conf(topology)
    validate_vm_conf(os_conf, inputs.provider, validate_image=not inputs.image)

    prepare_vm_confs(
        topology, os_conf, inputs.provider, inputs.image, ssh_pub_key, run_dir
    )
    return PreparedRun(topology, os_conf, credentials, ssh_pub_key)


def prepare_topology_run(inputs: RunInputs, run_dir: Path) -> PreparedRun:
    """Load the YAML inputs and validate the topology for status or destroy."""
    logger = get_logger("cli")
    topology = load_yaml_mapping(inputs.topology, "--topology")
    validate_conf(topology)
    credentials = resolve_merged_config(inputs.config, inputs.credentials)
    logger.info(
        "Provider: %s, topology: %s, env: %s",
        inputs.provider,
        inputs.topology,
        inputs.env,
    )
    return PreparedRun(
        topology=topology,
        os_conf={},
        credentials=credentials,
        ssh_pub_key=None,
    )
