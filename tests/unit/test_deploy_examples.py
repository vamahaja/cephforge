"""The files under deploy/ validate and hold no real secrets."""

import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
DEPLOY_OPENSHIFT = DEPLOY / "openshift"
CONTAINERFILE = DEPLOY / "Containerfile"
MANIFEST_FILES = sorted(DEPLOY_OPENSHIFT.glob("*.yaml"))
ALL_DEPLOY_FILES = sorted(p for p in DEPLOY.rglob("*") if p.is_file())

# Nothing in deploy/ may look like a real secret or a real host.
PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*")
LONG_BASE64_RE = re.compile(r"[A-Za-z0-9+/]{40,}={0,2}")
SSH_KEY_RE = re.compile(r"\b(ssh-(rsa|ed25519|dss)|ecdsa-sha2-\S+)\s+AAAA\S{20,}")
URL_RE = re.compile(r"https?://[^\s\"'<>]+")
INTERNAL_HOST_RE = re.compile(r"(ibm\.com|redhat\.com|\.ceph\.|magna\d+)", re.I)


def rel(path: Path) -> str:
    return str(path.relative_to(ROOT))


def validate_containerfile_user(text: str) -> None:
    """The final USER instruction in Containerfile must be numeric and non-zero."""
    user_matches = re.findall(r"^\s*USER\s+(\S+)", text, re.MULTILINE)
    if not user_matches:
        raise ValueError("Containerfile must specify a USER instruction")
    final_user = user_matches[-1]
    if not final_user.isdigit() or int(final_user) == 0:
        raise ValueError(
            f"Containerfile final USER must be numeric and non-zero, got '{final_user}'"
        )


def validate_containerfile_uv_version(text: str) -> None:
    """The uv image must resolve to an exact pinned version (not latest)."""
    args = dict(re.findall(r"^\s*ARG\s+([A-Za-z0-9_]+)=(\S+)", text, re.MULTILINE))
    uv_from = re.findall(r"--from=ghcr\.io/astral-sh/uv:([^\s]+)", text)
    if not uv_from:
        raise ValueError(
            "Containerfile must copy uv from ghcr.io/astral-sh/uv:<version>"
        )
    tag = uv_from[0]
    for k, v in args.items():
        tag = tag.replace(f"${{{k}}}", v).replace(f"${k}", v)
    if tag == "latest" or not tag or "$" in tag:
        raise ValueError(
            f"uv image tag must be pinned to an exact version, got '{tag}'"
        )
    if not re.match(r"^\d+\.\d+", tag):
        raise ValueError(f"uv image tag must be an exact numeric version, got '{tag}'")


def validate_containerfile_entrypoint(text: str) -> None:
    """ENTRYPOINT must not use 'uv run'."""
    entrypoint_matches = re.findall(r"^\s*ENTRYPOINT\s+(.+)", text, re.MULTILINE)
    if not entrypoint_matches:
        raise ValueError("Containerfile must specify an ENTRYPOINT")
    for ep in entrypoint_matches:
        if "uv run" in ep or re.search(r'["\']uv["\']\s*,\s*["\']run["\']', ep):
            raise ValueError(f"ENTRYPOINT must not use 'uv run': {ep}")


def validate_containerfile(text: str) -> None:
    validate_containerfile_user(text)
    validate_containerfile_uv_version(text)
    validate_containerfile_entrypoint(text)


def validate_manifest_structure(doc: dict) -> None:
    if not isinstance(doc, dict):
        raise ValueError("Manifest document must be a dictionary")
    if not doc.get("apiVersion") or not isinstance(doc["apiVersion"], str):
        raise ValueError("Manifest must have a non-empty string apiVersion")
    if not doc.get("kind") or not isinstance(doc["kind"], str):
        raise ValueError("Manifest must have a non-empty string kind")
    metadata = doc.get("metadata")
    if not isinstance(metadata, dict) or not metadata.get("name"):
        raise ValueError("Manifest metadata must have a name")


def validate_pod_manifest(doc: dict) -> None:
    """Validate security settings, resource limits and volumes of a Pod manifest."""
    if doc.get("kind") != "Pod":
        return

    pod_spec = doc.get("spec", {})

    # Pod-level security context
    pod_sc = pod_spec.get("securityContext", {})
    if pod_sc.get("runAsNonRoot") is not True:
        raise ValueError("Pod securityContext must have runAsNonRoot: true")
    seccomp = pod_sc.get("seccompProfile", {})
    if seccomp.get("type") != "RuntimeDefault":
        raise ValueError(
            "Pod securityContext must have seccompProfile.type: RuntimeDefault"
        )
    if pod_sc.get("runAsUser") == 0:
        raise ValueError("Pod securityContext must not specify runAsUser: 0")

    # Containers security context & resources
    containers = pod_spec.get("containers", [])
    if not containers:
        raise ValueError("Pod must define at least one container")

    mounts_by_volume_name = {}
    for c in containers:
        c_sc = c.get("securityContext", {})
        if c_sc.get("runAsNonRoot") is not True:
            raise ValueError(
                "Pod container securityContext must have runAsNonRoot: true"
            )
        if c_sc.get("readOnlyRootFilesystem") is not True:
            raise ValueError(
                "Pod container securityContext must have readOnlyRootFilesystem: true"
            )
        if c_sc.get("allowPrivilegeEscalation") is not False:
            raise ValueError(
                "Pod container securityContext must have "
                "allowPrivilegeEscalation: false"
            )
        caps = c_sc.get("capabilities", {})
        if caps.get("drop") != ["ALL"]:
            raise ValueError(
                "Pod container securityContext must have capabilities.drop: [ALL]"
            )
        c_seccomp = c_sc.get("seccompProfile", {})
        if c_seccomp.get("type") != "RuntimeDefault":
            raise ValueError(
                "Pod container securityContext must have "
                "seccompProfile.type: RuntimeDefault"
            )
        if c_sc.get("privileged") is True:
            raise ValueError("Pod container must not be privileged")
        if c_sc.get("runAsUser") == 0:
            raise ValueError(
                "Pod container securityContext must not specify runAsUser: 0"
            )

        res = c.get("resources", {})
        req = res.get("requests", {})
        lim = res.get("limits", {})
        if "cpu" not in req or "memory" not in req:
            raise ValueError(
                "Pod container resources must have cpu and memory requests"
            )
        if "cpu" not in lim or "memory" not in lim:
            raise ValueError("Pod container resources must have cpu and memory limits")

        for mount in c.get("volumeMounts", []):
            mounts_by_volume_name[mount.get("name")] = mount

    # Secret volumes must be read-only and have defaultMode 0400 (256)
    volumes = pod_spec.get("volumes", [])
    for v in volumes:
        if "secret" in v:
            sec = v["secret"]
            mode = sec.get("defaultMode")
            # 0400 in YAML parses as octal 0o400 = 256
            if mode not in (0o400, 256, "0400"):
                raise ValueError(
                    f"Secret volume '{v.get('name')}' must have defaultMode: 0400, "
                    f"got {mode!r}"
                )
            mount = mounts_by_volume_name.get(v.get("name"))
            if not mount or mount.get("readOnly") is not True:
                raise ValueError(
                    f"Secret volume '{v.get('name')}' must be mounted "
                    "with readOnly: true"
                )


def _check_placeholder_scalar(val: str, key_path: str = "") -> None:
    if PRIVATE_KEY_RE.search(val) or JWT_RE.search(val) or SSH_KEY_RE.search(val):
        raise ValueError(
            f"Secret template key '{key_path}' contains real key or token pattern"
        )
    if INTERNAL_HOST_RE.search(val):
        raise ValueError(
            f"Secret template key '{key_path}' contains internal host pattern"
        )
    # Value must be a placeholder <...> or an example host or empty
    stripped = val.strip()
    if stripped.startswith("<") and stripped.endswith(">"):
        return
    if (
        "example.com" in stripped
        or stripped.endswith(".invalid")
        or stripped in ("", "{}")
    ):
        return
    raise ValueError(
        f"Secret template key '{key_path}' contains non-placeholder value: '{val}'"
    )


def _validate_placeholder_tree(obj: object, path: str = "") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            _validate_placeholder_tree(v, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _validate_placeholder_tree(item, f"{path}[{idx}]")
    elif isinstance(obj, str):
        _check_placeholder_scalar(obj, path)


def validate_secret_manifest(doc: dict) -> None:
    """Secret template manifests must contain only placeholder values."""
    if doc.get("kind") != "Secret":
        return

    string_data = doc.get("stringData", {})
    if not string_data and not doc.get("data"):
        raise ValueError("Secret manifest must define stringData or data")

    for key, raw_val in string_data.items():
        if not isinstance(raw_val, str):
            raise ValueError(f"Secret stringData['{key}'] must be a string")
        # Try parsing as embedded YAML if multi-line
        if "\n" in raw_val.strip():
            parsed = yaml.safe_load(raw_val)
            if isinstance(parsed, (dict, list)):
                _validate_placeholder_tree(parsed, key)
                continue
        _check_placeholder_scalar(raw_val, key)


def test_deploy_manifest_files_are_found():
    names = {rel(p) for p in MANIFEST_FILES}
    assert "deploy/openshift/serviceaccount.yaml" in names
    assert "deploy/openshift/secret-config.yaml" in names
    assert "deploy/openshift/secret-ssh-key.yaml" in names
    assert "deploy/openshift/pod.yaml" in names


def test_containerfile_passes_validation():
    text = CONTAINERFILE.read_text(encoding="utf-8")
    validate_containerfile(text)


def test_pod_template_passes_validation():
    # The template is the starting point of every new Pod: it must already
    # satisfy the rules that the manifests below deploy/ are held to.
    path = ROOT / "templates" / "deploy" / "pod.yaml"
    docs = list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
    assert len(docs) == 1
    validate_manifest_structure(docs[0])
    validate_pod_manifest(docs[0])


@pytest.mark.parametrize(
    "path",
    [DEPLOY_OPENSHIFT / "pod.yaml", ROOT / "templates" / "deploy" / "pod.yaml"],
    ids=["deploy", "template"],
)
def test_pod_image_comes_from_the_environment(path):
    # The guides apply the file with `envsubst '${CEPHFORGE_IMAGE}'`, so the
    # image must be that variable and not a fixed (or placeholder) name.
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    images = [c["image"] for c in doc["spec"]["containers"]]
    assert images == ["${CEPHFORGE_IMAGE}"]


@pytest.mark.parametrize("path", MANIFEST_FILES, ids=rel)
def test_manifest_documents_parse_and_validate(path):
    text = path.read_text(encoding="utf-8")
    docs = list(yaml.safe_load_all(text))
    assert docs, f"No YAML documents in {path}"
    for doc in docs:
        validate_manifest_structure(doc)
        validate_pod_manifest(doc)
        validate_secret_manifest(doc)


@pytest.mark.parametrize("path", ALL_DEPLOY_FILES, ids=rel)
class TestDeployNoSecrets:
    def test_no_private_key(self, path):
        assert not PRIVATE_KEY_RE.search(path.read_text(encoding="utf-8"))

    def test_no_jwt_or_long_base64(self, path):
        text = path.read_text(encoding="utf-8")
        assert not JWT_RE.search(text)
        assert not LONG_BASE64_RE.search(text)

    def test_no_public_key_material(self, path):
        assert not SSH_KEY_RE.search(path.read_text(encoding="utf-8"))

    def test_no_internal_hosts(self, path):
        assert not INTERNAL_HOST_RE.search(path.read_text(encoding="utf-8"))

    def test_urls_use_reserved_or_placeholder_hosts(self, path):
        for url in URL_RE.findall(path.read_text(encoding="utf-8")):
            host = urlsplit(url).hostname or ""
            assert host.endswith(".invalid") or host == "example.com", url


# =============================================================================
# Negative test cases proving validation helpers catch invalid / insecure samples
# =============================================================================


class TestContainerfileNegatives:
    def test_rejects_missing_user(self):
        text = (
            "FROM python:3.12-slim\n"
            "ARG UV_VERSION=0.14.0\n"
            "COPY --from=ghcr.io/astral-sh/uv:${UV_VERSION} /uv /bin/\n"
            'ENTRYPOINT ["cephforge"]\n'
        )
        with pytest.raises(
            ValueError, match="Containerfile must specify a USER instruction"
        ):
            validate_containerfile(text)

    def test_rejects_root_user_name(self):
        text = (
            "FROM python:3.12-slim\n"
            "ARG UV_VERSION=0.14.0\n"
            "COPY --from=ghcr.io/astral-sh/uv:${UV_VERSION} /uv /bin/\n"
            "USER root\n"
            'ENTRYPOINT ["cephforge"]\n'
        )
        with pytest.raises(ValueError, match="final USER must be numeric and non-zero"):
            validate_containerfile(text)

    def test_rejects_zero_uid(self):
        text = (
            "FROM python:3.12-slim\n"
            "ARG UV_VERSION=0.14.0\n"
            "COPY --from=ghcr.io/astral-sh/uv:${UV_VERSION} /uv /bin/\n"
            "USER 0\n"
            'ENTRYPOINT ["cephforge"]\n'
        )
        with pytest.raises(ValueError, match="final USER must be numeric and non-zero"):
            validate_containerfile(text)

    def test_rejects_unpinned_uv_tag(self):
        text = (
            "FROM python:3.12-slim\n"
            "COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/\n"
            "USER 1001\n"
            'ENTRYPOINT ["cephforge"]\n'
        )
        with pytest.raises(
            ValueError, match="uv image tag must be pinned to an exact version"
        ):
            validate_containerfile(text)

    def test_rejects_missing_uv_arg(self):
        text = (
            "FROM python:3.12-slim\n"
            "COPY --from=ghcr.io/astral-sh/uv:${UV_VERSION} /uv /bin/\n"
            "USER 1001\n"
            'ENTRYPOINT ["cephforge"]\n'
        )
        with pytest.raises(
            ValueError, match="uv image tag must be pinned to an exact version"
        ):
            validate_containerfile(text)

    def test_rejects_missing_entrypoint(self):
        text = (
            "FROM python:3.12-slim\n"
            "ARG UV_VERSION=0.14.0\n"
            "COPY --from=ghcr.io/astral-sh/uv:${UV_VERSION} /uv /bin/\n"
            "USER 1001\n"
        )
        with pytest.raises(
            ValueError, match="Containerfile must specify an ENTRYPOINT"
        ):
            validate_containerfile(text)

    def test_rejects_uv_run_in_entrypoint(self):
        text = (
            "FROM python:3.12-slim\n"
            "ARG UV_VERSION=0.14.0\n"
            "COPY --from=ghcr.io/astral-sh/uv:${UV_VERSION} /uv /bin/\n"
            "USER 1001\n"
            'ENTRYPOINT ["uv", "run", "cephforge"]\n'
        )
        with pytest.raises(ValueError, match="ENTRYPOINT must not use 'uv run'"):
            validate_containerfile(text)


def _sample_valid_pod_doc() -> dict:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": "test-pod"},
        "spec": {
            "securityContext": {
                "runAsNonRoot": True,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [
                {
                    "name": "cephforge",
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "readOnlyRootFilesystem": True,
                        "runAsNonRoot": True,
                        "capabilities": {"drop": ["ALL"]},
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                    "resources": {
                        "requests": {"cpu": "250m", "memory": "512Mi"},
                        "limits": {"cpu": "1", "memory": "1Gi"},
                    },
                    "volumeMounts": [
                        {
                            "name": "config",
                            "mountPath": "/etc/cephforge/config",
                            "readOnly": True,
                        }
                    ],
                }
            ],
            "volumes": [
                {
                    "name": "config",
                    "secret": {
                        "secretName": "cephforge-config",
                        "defaultMode": 0o400,
                    },
                }
            ],
        },
    }


class TestPodManifestNegatives:
    def test_rejects_missing_pod_run_as_non_root(self):
        doc = _sample_valid_pod_doc()
        del doc["spec"]["securityContext"]["runAsNonRoot"]
        with pytest.raises(
            ValueError, match="Pod securityContext must have runAsNonRoot: true"
        ):
            validate_pod_manifest(doc)

    def test_rejects_missing_pod_seccomp(self):
        doc = _sample_valid_pod_doc()
        doc["spec"]["securityContext"]["seccompProfile"] = {"type": "Unconfined"}
        with pytest.raises(
            ValueError,
            match=r"Pod securityContext must have seccompProfile\.type",
        ):
            validate_pod_manifest(doc)

    def test_rejects_pod_run_as_user_zero(self):
        doc = _sample_valid_pod_doc()
        doc["spec"]["securityContext"]["runAsUser"] = 0
        with pytest.raises(
            ValueError, match="Pod securityContext must not specify runAsUser: 0"
        ):
            validate_pod_manifest(doc)

    def test_rejects_container_allow_privilege_escalation(self):
        doc = _sample_valid_pod_doc()
        doc["spec"]["containers"][0]["securityContext"]["allowPrivilegeEscalation"] = (
            True
        )
        with pytest.raises(
            ValueError,
            match="Pod container securityContext must have allowPrivilegeEscalation",
        ):
            validate_pod_manifest(doc)

    def test_rejects_container_writable_rootfs(self):
        doc = _sample_valid_pod_doc()
        doc["spec"]["containers"][0]["securityContext"]["readOnlyRootFilesystem"] = (
            False
        )
        with pytest.raises(
            ValueError,
            match="Pod container securityContext must have readOnlyRootFilesystem",
        ):
            validate_pod_manifest(doc)

    def test_rejects_container_missing_cap_drop_all(self):
        doc = _sample_valid_pod_doc()
        doc["spec"]["containers"][0]["securityContext"]["capabilities"] = {
            "drop": ["NET_RAW"]
        }
        with pytest.raises(
            ValueError,
            match=r"Pod container securityContext must have capabilities\.drop",
        ):
            validate_pod_manifest(doc)

    def test_rejects_container_privileged(self):
        doc = _sample_valid_pod_doc()
        doc["spec"]["containers"][0]["securityContext"]["privileged"] = True
        with pytest.raises(ValueError, match="Pod container must not be privileged"):
            validate_pod_manifest(doc)

    def test_rejects_missing_container_resources(self):
        doc = _sample_valid_pod_doc()
        doc["spec"]["containers"][0]["resources"] = {}
        with pytest.raises(
            ValueError,
            match="Pod container resources must have cpu and memory requests",
        ):
            validate_pod_manifest(doc)

    def test_rejects_secret_volume_not_readonly(self):
        doc = _sample_valid_pod_doc()
        doc["spec"]["containers"][0]["volumeMounts"][0]["readOnly"] = False
        with pytest.raises(ValueError, match="must be mounted with readOnly: true"):
            validate_pod_manifest(doc)

    def test_rejects_secret_volume_wrong_default_mode(self):
        doc = _sample_valid_pod_doc()
        doc["spec"]["volumes"][0]["secret"]["defaultMode"] = 0o644
        with pytest.raises(ValueError, match="must have defaultMode: 0400"):
            validate_pod_manifest(doc)


class TestSecretManifestNegatives:
    def test_rejects_real_private_key_in_secret_template(self):
        doc = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": "secret-ssh"},
            "stringData": {
                "id_ed25519": (
                    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
                    "test\n"
                    "-----END OPENSSH PRIVATE KEY-----"
                )
            },
        }
        with pytest.raises(ValueError, match="contains real key or token pattern"):
            validate_secret_manifest(doc)

    def test_rejects_real_internal_host_in_secret_template(self):
        doc = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": "secret-config"},
            "stringData": {
                "cephforge.yaml": (
                    "provider:\n  ocpvirt:\n    server: api.rdu.redhat.com\n"
                )
            },
        }
        with pytest.raises(ValueError, match="contains internal host pattern"):
            validate_secret_manifest(doc)

    def test_rejects_arbitrary_non_placeholder_value_in_secret(self):
        doc = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": "secret-config"},
            "stringData": {"token": "my-production-secret-token"},
        }
        with pytest.raises(ValueError, match="contains non-placeholder value"):
            validate_secret_manifest(doc)
