"""Tests for cephforge.cluster.build (manifest lookups are faked)."""

from types import SimpleNamespace

import pytest

from cephforge.cluster import build as b
from cephforge.core.exceptions import ValidationError
from cephforge.manifest import BuildRecord
from cephforge.manifest.models import BuildList

REPO = "https://repo.invalid/ceph"
IMAGE = "registry.invalid/ceph/ceph:1"


def args(**kw):
    values = dict(
        flavor="redhat",
        release="9.1",
        build="latest",
        datacenter=None,
        ceph_repo_url=None,
        ceph_base_image=None,
    )
    values.update(kw)
    return SimpleNamespace(**values)


def record(build="nightly", **kw):
    values = dict(
        flavor="redhat",
        release="9.1",
        build=build,
        ceph_version="19.2.3-1",
        repositories={"default": {"rhel-9": REPO}, "dc1": {"rhel-9": REPO + "/dc1"}},
        images={"ceph-base": IMAGE, "grafana": "registry.invalid/grafana:1"},
    )
    values.update(kw)
    return BuildRecord(**values)


@pytest.fixture
def manifest(monkeypatch):
    """Serve the records of ``manifest.records``; remember the filters."""
    state = SimpleNamespace(records=[record()], calls=[], configs=[])

    def fake_list_builds(config, flavor, **kwargs):
        state.calls.append((flavor, kwargs))
        return BuildList(records=state.records, missing_releases=[])

    def fake_parse_config(data):
        state.configs.append(data)
        return "config"

    monkeypatch.setattr(b, "parse_config", fake_parse_config)
    monkeypatch.setattr(b, "list_builds", fake_list_builds)
    return state


class TestBuildInputs:
    def test_manifest_selection(self):
        inputs = b.build_inputs_from_args(args())
        assert (inputs.flavor, inputs.release, inputs.build) == (
            "redhat",
            "9.1",
            "latest",
        )

    def test_overrides_need_no_release(self):
        inputs = b.build_inputs_from_args(
            args(release=None, build=None, ceph_repo_url=REPO, ceph_base_image=IMAGE)
        )
        assert inputs.ceph_repo_url == REPO

    @pytest.mark.parametrize(
        "kw",
        [
            {"release": None},
            {"build": None},
            {"ceph_repo_url": REPO, "release": None},
            {"ceph_base_image": IMAGE, "build": None},
        ],
    )
    def test_release_and_build_required_without_both_overrides(self, kw):
        with pytest.raises(ValidationError, match="--release and --build"):
            b.build_inputs_from_args(args(**kw))

    def test_unknown_flavor(self):
        with pytest.raises(ValidationError, match="--flavor"):
            b.build_inputs_from_args(args(flavor="rhceph"))

    @pytest.mark.parametrize(
        "url",
        [
            "http://repo.invalid/x",
            "https://user:pw@repo.invalid/x",
            "https://repo.invalid/x?token=1",
            "https://repo.invalid/x y",
            "https://[repo.invalid/x",
            "repo.invalid/x",
        ],
    )
    def test_repo_url_must_be_plain_https(self, url):
        with pytest.raises(ValidationError, match="--ceph-repo-url") as exc:
            b.build_inputs_from_args(args(ceph_repo_url=url))
        assert "pw" not in str(exc.value)

    def test_image_characters(self):
        with pytest.raises(ValidationError, match="--ceph-base-image"):
            b.build_inputs_from_args(args(ceph_base_image="img; rm -rf /"))


class TestResolveBuild:
    def test_both_overrides_skip_the_manifest(self, manifest):
        resolved = b.resolve_build(
            b.BuildInputs(ceph_repo_url=REPO, ceph_base_image=IMAGE), "rhel-9"
        )
        assert resolved.ceph_repo_url == REPO
        assert resolved.ceph_base_image == IMAGE
        assert manifest.calls == []

    def test_resolves_from_the_manifest(self, manifest):
        inputs = b.build_inputs_from_args(args())
        resolved = b.resolve_build(inputs, "rhel-9")
        assert resolved.ceph_repo_url == REPO
        assert resolved.ceph_base_image == IMAGE
        assert resolved.ceph_version == "19.2.3-1"
        assert resolved.images == {"grafana": "registry.invalid/grafana:1"}
        flavor, kwargs = manifest.calls[0]
        assert flavor == "redhat"
        assert kwargs["release"] == "9.1" and kwargs["build"] == "latest"
        assert kwargs["os_name"] == "rhel-9"

    def test_datacenter_selects_the_repository(self, manifest):
        inputs = b.build_inputs_from_args(args(datacenter="dc1"))
        assert b.resolve_build(inputs, "rhel-9").ceph_repo_url == REPO + "/dc1"

    def test_one_override_wins_over_the_manifest(self, manifest):
        inputs = b.build_inputs_from_args(args(ceph_base_image="other.invalid/ceph:2"))
        resolved = b.resolve_build(inputs, "rhel-9")
        assert resolved.ceph_base_image == "other.invalid/ceph:2"
        assert resolved.ceph_repo_url == REPO

    def test_manifest_settings_come_from_the_merged_configuration(self, manifest):
        merged = {"manifest": {"ref": "other"}}
        b.resolve_build(b.build_inputs_from_args(args()), "rhel-9", merged)
        assert manifest.configs == [merged]

    def test_repo_override_does_not_filter_by_repository(self, manifest):
        inputs = b.build_inputs_from_args(
            args(ceph_repo_url="https://other.invalid/repo", datacenter="dc9")
        )
        resolved = b.resolve_build(inputs, "rhel-9")
        _, kwargs = manifest.calls[0]
        assert kwargs["os_name"] is None and kwargs["datacenter"] is None
        assert resolved.ceph_repo_url == "https://other.invalid/repo"
        assert resolved.ceph_base_image == IMAGE

    def test_released_builds_use_the_default_images(self, manifest):
        manifest.records = [record(build="released")]
        resolved = b.resolve_build(b.build_inputs_from_args(args()), "rhel-9")
        assert resolved.images == {}
        assert resolved.ceph_base_image == IMAGE

    def test_no_match(self, manifest):
        manifest.records = []
        with pytest.raises(ValidationError, match="No build matches"):
            b.resolve_build(b.build_inputs_from_args(args()), "rhel-9")

    def test_several_matches_are_listed(self, manifest):
        manifest.records = [record(build="nightly"), record(build="z1")]
        with pytest.raises(ValidationError) as exc:
            b.resolve_build(b.build_inputs_from_args(args()), "rhel-9")
        assert "9.1/nightly" in str(exc.value) and "9.1/z1" in str(exc.value)

    def test_no_repository_for_the_os(self, manifest):
        with pytest.raises(ValidationError, match="no repository"):
            b.resolve_build(b.build_inputs_from_args(args()), "rhel-10")

    def test_no_base_image(self, manifest):
        manifest.records = [record(images={})]
        with pytest.raises(ValidationError, match="ceph-base"):
            b.resolve_build(b.build_inputs_from_args(args()), "rhel-9")

    def test_manifest_repository_must_be_https(self, manifest):
        manifest.records = [record(repositories={"default": {"rhel-9": "http://x/y"}})]
        with pytest.raises(ValidationError, match="https"):
            b.resolve_build(b.build_inputs_from_args(args()), "rhel-9")
