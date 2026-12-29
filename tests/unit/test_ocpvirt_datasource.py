"""Tests for provision datasource: the import engine and the CLI command."""

import logging
import struct
from types import SimpleNamespace

import pytest
import requests
import yaml

from cephforge import cli
from cephforge.cli import exit_codes
from cephforge.cli.provision import datasource as datasource_cmd
from cephforge.core import logger as log
from cephforge.core.exceptions import NodeError, ProviderError, ValidationError
from cephforge.providers.ocpvirt import datasource as ds
from cephforge.providers.ocpvirt.config import artifactory_token
from tests.unit.ocpvirt_fakes import FakeKubeApi, make_config, make_poller

PLACEHOLDER_ART = "placeholder-art-0000"
QCOW2_URL = "https://artifactory.example.invalid/repo/ceph-image-1.qcow2"
ISO_URL = "https://images.example.invalid/rhel.iso"
GIB = 1024**3


def _importer(api, url=QCOW2_URL, token=PLACEHOLDER_ART, size="9Gi", **kwargs):
    return ds.DataSourceImporter(
        api,
        make_config(),
        "ceph-image",
        url,
        artifactory_token=token,
        poller=make_poller(),
        size_fn=lambda _url, _token: size,
        **kwargs,
    )


def _qcow2_header(virtual_size):
    return b"QFI\xfb" + b"\x00" * 20 + struct.pack(">Q", virtual_size)


class FakeResponse:
    def __init__(self, content=b"", headers=None, status=200):
        self.content = content
        self.headers = headers or {}
        self.status = status

    @property
    def is_redirect(self):
        return 300 <= self.status < 400 and "Location" in self.headers

    def close(self):
        pass

    def raise_for_status(self):
        if self.status >= 400:
            raise requests.HTTPError("failed")

    def iter_content(self, chunk_size=1):
        yield self.content


class TestNamesAndUrls:
    def test_valid_name(self):
        assert ds.validate_datasource_name("ceph-image-2026") == "ceph-image-2026"

    @pytest.mark.parametrize("name", ["", "Upper", "a_b", "-a", "a" * 55])
    def test_invalid_name(self, name):
        with pytest.raises(ValidationError):
            ds.validate_datasource_name(name)

    @pytest.mark.parametrize(
        "url", [QCOW2_URL, ISO_URL, ISO_URL.upper().replace("HTTPS", "https")]
    )
    def test_valid_url(self, url):
        assert ds.validate_source_url(url) == url

    @pytest.mark.parametrize(
        "url",
        [
            "http://host.invalid/a.qcow2",
            "https://user:pw@host.invalid/a.qcow2",
            "https://:pw@host.invalid/a.qcow2",
            "https://@host.invalid/a.qcow2",
            "https://[bad/a.qcow2",
            "https://[bad]/a.qcow2",
            "https://host.invalid/a.img",
            "https://host.invalid/a b.qcow2",
            "ftp://host.invalid/a.iso",
            "",
        ],
    )
    def test_invalid_url(self, url):
        with pytest.raises(ValidationError) as exc:
            ds.validate_source_url(url)
        assert "pw" not in str(exc.value)

    def test_artifactory_detection(self):
        assert ds.is_artifactory_url(QCOW2_URL)
        assert not ds.is_artifactory_url(ISO_URL)


class TestSizing:
    def test_qcow2_virtual_size(self):
        assert ds.qcow2_virtual_size(_qcow2_header(10 * GIB)) == 10 * GIB

    def test_qcow2_bad_magic(self):
        with pytest.raises(ProviderError):
            ds.qcow2_virtual_size(b"X" * 32)

    def test_padding_rounds_up_to_gi(self):
        assert ds.padded_size(10 * GIB) == "11Gi"  # 10.6 Gi
        assert ds.padded_size(1) == "1Gi"

    def test_qcow2_uses_header_virtual_size(self, monkeypatch):
        seen = {}

        def fake_request(method, url, headers, **kwargs):
            seen.update(headers, method=method, redirects=kwargs["allow_redirects"])
            return FakeResponse(_qcow2_header(20 * GIB))

        monkeypatch.setattr(ds.requests, "request", fake_request)
        assert ds.fetch_image_size(QCOW2_URL, PLACEHOLDER_ART) == "22Gi"
        assert seen["Authorization"] == f"Bearer {PLACEHOLDER_ART}"
        assert seen["Range"] == "bytes=0-31"
        assert seen["method"] == "GET"
        assert seen["redirects"] is False

    def test_iso_uses_content_length(self, monkeypatch):
        seen = {}

        def fake_request(method, url, headers, **kwargs):
            seen.update(headers, method=method)
            return FakeResponse(headers={"Content-Length": str(4 * GIB)})

        monkeypatch.setattr(ds.requests, "request", fake_request)
        assert ds.fetch_image_size(ISO_URL) == "5Gi"
        assert "Authorization" not in seen
        assert seen["method"] == "HEAD"

    def test_missing_content_length(self, monkeypatch):
        monkeypatch.setattr(
            ds.requests, "request", lambda *a, **k: FakeResponse(headers={})
        )
        with pytest.raises(ProviderError):
            ds.fetch_image_size(ISO_URL)

    def test_http_error_hides_details(self, monkeypatch):
        monkeypatch.setattr(
            ds.requests, "request", lambda *a, **k: FakeResponse(status=401)
        )
        with pytest.raises(ProviderError) as exc:
            ds.fetch_image_size(ISO_URL, PLACEHOLDER_ART)
        assert PLACEHOLDER_ART not in str(exc.value)

    def test_https_redirect_is_followed_without_token_on_other_host(self, monkeypatch):
        calls = []

        def fake_request(method, url, headers, **kwargs):
            calls.append((url, dict(headers)))
            if len(calls) == 1:
                return FakeResponse(
                    status=302, headers={"Location": "https://cdn.invalid/a.iso"}
                )
            return FakeResponse(headers={"Content-Length": str(GIB)})

        monkeypatch.setattr(ds.requests, "request", fake_request)
        assert ds.fetch_image_size(ISO_URL, PLACEHOLDER_ART) == "2Gi"
        assert calls[0][1]["Authorization"] == f"Bearer {PLACEHOLDER_ART}"
        assert calls[1][0] == "https://cdn.invalid/a.iso"
        assert "Authorization" not in calls[1][1]

    def test_same_host_redirect_keeps_token(self, monkeypatch):
        calls = []

        def fake_request(method, url, headers, **kwargs):
            calls.append(dict(headers))
            if len(calls) == 1:
                return FakeResponse(status=301, headers={"Location": "/other.iso"})
            return FakeResponse(headers={"Content-Length": str(GIB)})

        monkeypatch.setattr(ds.requests, "request", fake_request)
        ds.fetch_image_size("https://artifactory.example.invalid/a.iso", "tok-1")
        assert "Authorization" in calls[1]

    def test_other_port_redirect_drops_token(self, monkeypatch):
        calls = []

        def fake_request(method, url, headers, **kwargs):
            calls.append(dict(headers))
            if len(calls) == 1:
                return FakeResponse(
                    status=302,
                    headers={
                        "Location": "https://artifactory.example.invalid:8443/a.iso"
                    },
                )
            return FakeResponse(headers={"Content-Length": str(GIB)})

        monkeypatch.setattr(ds.requests, "request", fake_request)
        ds.fetch_image_size("https://artifactory.example.invalid/a.iso", "tok-1")
        assert "Authorization" in calls[0]
        assert "Authorization" not in calls[1]

    def test_explicit_default_port_redirect_keeps_token(self, monkeypatch):
        calls = []

        def fake_request(method, url, headers, **kwargs):
            calls.append(dict(headers))
            if len(calls) == 1:
                return FakeResponse(
                    status=302,
                    headers={
                        "Location": "https://artifactory.example.invalid:443/a.iso"
                    },
                )
            return FakeResponse(headers={"Content-Length": str(GIB)})

        monkeypatch.setattr(ds.requests, "request", fake_request)
        ds.fetch_image_size("https://artifactory.example.invalid/a.iso", "tok-1")
        assert "Authorization" in calls[1]

    def test_redirect_to_http_is_rejected(self, monkeypatch):
        calls = []

        def fake_request(method, url, headers, **kwargs):
            calls.append(url)
            return FakeResponse(
                status=302, headers={"Location": "http://plain.invalid/a.iso"}
            )

        monkeypatch.setattr(ds.requests, "request", fake_request)
        with pytest.raises(ProviderError) as exc:
            ds.fetch_image_size(ISO_URL, PLACEHOLDER_ART)
        assert "non-https" in str(exc.value)
        assert len(calls) == 1

    def test_redirect_loop_is_rejected(self, monkeypatch):
        monkeypatch.setattr(
            ds.requests,
            "request",
            lambda *a, **k: FakeResponse(
                status=302, headers={"Location": "https://loop.invalid/a.iso"}
            ),
        )
        with pytest.raises(ProviderError) as exc:
            ds.fetch_image_size(ISO_URL)
        assert "too many" in str(exc.value)


class TestImporter:
    def test_qcow2_artifactory_flow(self):
        api = FakeKubeApi()
        _importer(api).run()

        datasource = api.objects[("datasources", "test-ns", "ceph-image")]
        assert datasource["spec"]["source"]["snapshot"] == {
            "name": "ceph-image",
            "namespace": "test-ns",
        }
        snapshot = api.objects[("volumesnapshots", "test-ns", "ceph-image")]
        assert snapshot["spec"]["source"]["persistentVolumeClaimName"] == (
            "ceph-image-import"
        )
        # Temporary objects are gone, the snapshot and DataSource remain.
        assert api.names("datavolumes") == []
        assert api.pvc_deleted == ["ceph-image-import"]
        assert api.secrets == {}
        assert api.count("create", "secret") == 1
        creates = [p for o, p in api.calls if o == "create"]
        assert creates == ["secret", "datavolumes", "volumesnapshots", "datasources"]

    def test_datavolume_body(self, monkeypatch):
        api = FakeKubeApi()
        bodies = []
        original = api.delete_object

        def keep(group, version, plural, namespace, name):
            if plural == "datavolumes":
                bodies.append(dict(api.objects[(plural, namespace, name)]))
            original(group, version, plural, namespace, name)

        monkeypatch.setattr(api, "delete_object", keep)
        _importer(api, size="9Gi").run()
        spec = bodies[0]["spec"]
        assert spec["contentType"] == "kubevirt"
        assert spec["source"]["http"] == {
            "url": QCOW2_URL,
            "secretExtraHeaders": ["ceph-image-headers"],
        }
        assert spec["storage"]["resources"]["requests"]["storage"] == "9Gi"
        assert spec["storage"]["storageClassName"] == "test-sc"

    def test_secret_holds_bearer_header(self, monkeypatch):
        api = FakeKubeApi()
        secrets = []
        original = api.delete_secret

        def keep(name, namespace):
            secrets.append(api.secrets[name])
            original(name, namespace)

        monkeypatch.setattr(api, "delete_secret", keep)
        _importer(api).run()
        assert secrets[0].string_data == {
            "header": f"Authorization: Bearer {PLACEHOLDER_ART}"
        }

    def test_iso_without_artifactory_has_no_secret(self):
        api = FakeKubeApi()
        _importer(api, url=ISO_URL).run()
        assert api.count("create", "secret") == 0
        assert ("datasources", "test-ns", "ceph-image") in api.objects

    def test_artifactory_without_token_is_rejected(self):
        api = FakeKubeApi()
        with pytest.raises(ValidationError, match="artifactory.token"):
            _importer(api, token="")
        assert api.count("create", "secret") == 0

    @pytest.mark.parametrize(
        "plural, name",
        [
            ("datasources", "ceph-image"),
            ("volumesnapshots", "ceph-image"),
            ("datavolumes", "ceph-image-import"),
        ],
    )
    def test_existing_object_is_rejected(self, plural, name):
        api = FakeKubeApi()
        api.objects[(plural, "test-ns", name)] = {"metadata": {"name": name}}
        with pytest.raises(ProviderError) as exc:
            _importer(api).run()
        assert "already exists" in str(exc.value)
        assert api.count("create") == 0

    def test_existing_secret_is_rejected(self):
        api = FakeKubeApi()
        api.secrets["ceph-image-headers"] = object()
        with pytest.raises(ProviderError):
            _importer(api).run()
        assert "ceph-image-headers" in api.secrets

    def test_failed_import_cleans_up(self):
        api = FakeKubeApi()
        api.dv_phase = "Failed"
        with pytest.raises(NodeError):
            _importer(api).run()
        assert api.names("datavolumes") == []
        assert api.pvc_deleted == ["ceph-image-import"]
        assert api.secrets == {}
        assert api.names("datasources") == []
        assert api.names("volumesnapshots") == []

    def test_snapshot_timeout_removes_snapshot_and_temporaries(self):
        api = FakeKubeApi()
        api.snapshot_ready = False
        with pytest.raises(ProviderError) as exc:
            _importer(api, snapshot_timeout=30).run()
        assert "not ready" in str(exc.value)
        assert api.names("volumesnapshots") == []
        assert api.names("datavolumes") == []
        assert api.secrets == {}
        assert api.names("datasources") == []

    def test_interrupt_cleans_up(self):
        api = FakeKubeApi()
        importer = _importer(api)
        importer._create_snapshot = lambda: (_ for _ in ()).throw(KeyboardInterrupt())
        with pytest.raises(KeyboardInterrupt):
            importer.run()
        assert api.names("datavolumes") == []
        assert api.secrets == {}

    def test_datasource_failure_keeps_nothing_behind(self):
        api = FakeKubeApi()
        importer = _importer(api)
        importer._create_datasource = lambda: (_ for _ in ()).throw(
            ProviderError("boom")
        )
        with pytest.raises(ProviderError):
            importer.run()
        assert api.names("volumesnapshots") == []
        assert api.names("datavolumes") == []

    def test_cleanup_failure_does_not_mask_success(self, monkeypatch):
        api = FakeKubeApi()

        def failing(name, namespace):
            raise ds.KubeApiError("denied", 403)

        monkeypatch.setattr(api, "delete_secret", failing)
        _importer(api).run()
        assert ("datasources", "test-ns", "ceph-image") in api.objects

    def test_token_is_not_logged(self, caplog):
        api = FakeKubeApi()
        with caplog.at_level(logging.DEBUG):
            _importer(api).run()
        assert PLACEHOLDER_ART not in caplog.text

    def test_existing_pvc_is_rejected_and_kept(self):
        api = FakeKubeApi()
        unrelated = object()
        api.pvcs["ceph-image-import"] = unrelated
        with pytest.raises(ProviderError) as exc:
            _importer(api).run()
        assert "PersistentVolumeClaim" in str(exc.value)
        assert api.count("create") == 0
        assert api.pvcs["ceph-image-import"] is unrelated
        assert api.pvc_deleted == []

    def test_pvc_with_other_owner_is_not_deleted(self):
        api = FakeKubeApi()
        importer = _importer(api)
        original = importer._create_datavolume

        def create_and_swap_pvc(size):
            original(size)
            api.pvcs["ceph-image-import"] = SimpleNamespace(
                metadata=SimpleNamespace(
                    name="ceph-image-import",
                    owner_references=[
                        SimpleNamespace(kind="Pod", name="x", uid="other")
                    ],
                )
            )

        importer._create_datavolume = create_and_swap_pvc
        importer.run()
        assert api.pvc_deleted == []
        assert "ceph-image-import" in api.pvcs

    def test_pvc_owned_by_other_datavolume_uid_is_not_deleted(self):
        api = FakeKubeApi()
        importer = _importer(api)
        original = importer._create_datavolume

        def create_and_swap_pvc(size):
            original(size)
            api.pvcs["ceph-image-import"].metadata.owner_references[0].uid = "stale"

        importer._create_datavolume = create_and_swap_pvc
        importer.run()
        assert api.pvc_deleted == []

    def test_foreign_object_is_not_deleted_on_create_conflict(self):
        api = FakeKubeApi()
        foreign = {"metadata": {"name": "ceph-image", "labels": {}}}
        api.objects[("volumesnapshots", "test-ns", "ceph-image")] = foreign
        importer = _importer(api)
        importer._ensure_absent = lambda: None
        with pytest.raises(ds.KubeApiError):
            importer.run()
        assert api.objects[("volumesnapshots", "test-ns", "ceph-image")] is foreign
        assert api.names("datavolumes") == []

    def test_ambiguous_snapshot_create_is_reconciled_and_removed(self):
        api = FakeKubeApi()
        api.fail_after_create["volumesnapshots"] = ds.KubeApiError("timeout")
        with pytest.raises(ds.KubeApiError):
            _importer(api).run()
        assert api.names("volumesnapshots") == []
        assert api.names("datavolumes") == []
        assert api.secrets == {}

    def test_ambiguous_datasource_create_keeps_the_snapshot(self):
        api = FakeKubeApi()
        api.fail_after_create["datasources"] = ds.KubeApiError("timeout")
        with pytest.raises(ds.KubeApiError):
            _importer(api).run()
        assert ("datasources", "test-ns", "ceph-image") in api.objects
        assert ("volumesnapshots", "test-ns", "ceph-image") in api.objects
        assert api.names("datavolumes") == []

    def test_ambiguous_datavolume_create_is_cleaned_up(self):
        api = FakeKubeApi()
        api.fail_after_create["datavolumes"] = ds.KubeApiError("timeout")
        with pytest.raises(ds.KubeApiError):
            _importer(api).run()
        assert api.names("datavolumes") == []
        assert api.pvc_deleted == ["ceph-image-import"]
        assert api.secrets == {}

    def test_ambiguous_secret_create_is_cleaned_up(self):
        api = FakeKubeApi()
        original = api.create_secret

        def stored_then_failed(namespace, body):
            original(namespace, body)
            raise ds.KubeApiError("timeout")

        api.create_secret = stored_then_failed
        with pytest.raises(ds.KubeApiError):
            _importer(api).run()
        assert api.secrets == {}

    def test_foreign_datasource_keeps_the_snapshot(self):
        api = FakeKubeApi()
        importer = _importer(api)

        def foreign_datasource_then_fail():
            api.objects[("datasources", "test-ns", "ceph-image")] = {
                "metadata": {"name": "ceph-image", "labels": {}}
            }
            raise ProviderError("boom")

        importer._create_datasource = foreign_datasource_then_fail
        with pytest.raises(ProviderError):
            importer.run()
        assert ("volumesnapshots", "test-ns", "ceph-image") in api.objects

    def test_unknown_datasource_state_keeps_the_snapshot(self, monkeypatch):
        api = FakeKubeApi()
        original = api.get_object

        def get_object(group, version, plural, name, namespace=None):
            if plural == "datasources" and ("datasources", namespace, name) in (
                api.objects
            ):
                raise ds.KubeApiError("timeout")
            return original(group, version, plural, name, namespace)

        monkeypatch.setattr(api, "get_object", get_object)
        api.fail_after_create["datasources"] = ds.KubeApiError("timeout")
        with pytest.raises(ds.KubeApiError):
            _importer(api).run()
        assert ("volumesnapshots", "test-ns", "ceph-image") in api.objects


class TestConfigHelpers:
    def test_storage_class_override(self):
        config = make_config()
        assert config.with_storage_class("other-sc").storage_class == "other-sc"
        assert config.with_storage_class(None) is config
        assert config.with_storage_class("").storage_class == "test-sc"

    def test_storage_class_invalid(self):
        with pytest.raises(ValidationError):
            make_config().with_storage_class("Bad Name")

    def test_artifactory_token(self):
        assert artifactory_token({"artifactory": {"token": PLACEHOLDER_ART}}) == (
            PLACEHOLDER_ART
        )
        assert artifactory_token({}) == ""
        assert artifactory_token(None) == ""

    def test_artifactory_token_invalid(self):
        with pytest.raises(ValidationError) as exc:
            artifactory_token({"artifactory": {"token": "bad token!"}})
        assert "bad token" not in str(exc.value)
        with pytest.raises(ValidationError):
            artifactory_token({"artifactory": "x"})


NAMESPACE_CONF = {
    "server": "https://api.example.invalid:6443",
    "namespace": "ns-one",
    "storage_class": "ns-sc",
}


@pytest.fixture
def env(tmp_path, monkeypatch):
    ns_dir = tmp_path / "ocpvirt"
    ns_dir.mkdir()
    (ns_dir / "ns-one.yaml").write_text(yaml.safe_dump(NAMESPACE_CONF))
    monkeypatch.setattr(datasource_cmd, "OCPVIRT_CONF_DIR", ns_dir)
    cred = tmp_path / "cred.yaml"
    cred.write_text(
        yaml.safe_dump(
            {
                "provider": {"ocpvirt": {"token": "placeholder-bearer-0000"}},
                "artifactory": {"token": PLACEHOLDER_ART},
            }
        )
    )
    yield cred
    log.close_handlers()


def _argv(tmp_path, cred, *extra, alias="datasource"):
    return [
        "provision",
        alias,
        "--source-url",
        QCOW2_URL,
        "--name",
        "ceph-image",
        "--credentials",
        str(cred),
        "-c",
        "ocpvirt_namespace=ns-one",
        "--log-dir",
        str(tmp_path / "logs"),
        "--disable-console-log",
        *extra,
    ]


class TestCli:
    def test_alias_ds_resolves(self, tmp_path, env):
        args = cli.build_parser().parse_args(_argv(tmp_path, env, alias="ds"))
        assert args.func is datasource_cmd.run

    def test_missing_required_args(self):
        with pytest.raises(SystemExit) as exc:
            cli.build_parser().parse_args(["provision", "datasource"])
        assert exc.value.code == exit_codes.EXIT_USAGE

    def test_source_image_is_not_an_option(self, tmp_path, env):
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(
                _argv(tmp_path, env, "--source-image", "/tmp/a.qcow2")
            )

    def test_provider_defaults_to_ocpvirt(self, tmp_path, env):
        args = cli.build_parser().parse_args(_argv(tmp_path, env))
        assert datasource_cmd.validate_inputs(args).name == "ceph-image"

    def test_other_provider_is_rejected(self, tmp_path, env):
        args = cli.build_parser().parse_args(_argv(tmp_path, env, "--provider", "ibmc"))
        with pytest.raises(ValidationError) as exc:
            datasource_cmd.validate_inputs(args)
        assert "ocpvirt" in str(exc.value)

    def test_bad_extension_is_rejected(self, tmp_path, env):
        args = cli.build_parser().parse_args(_argv(tmp_path, env))
        args.source_url = "https://host.invalid/a.img"
        with pytest.raises(ValidationError):
            datasource_cmd.validate_inputs(args)

    def test_namespace_is_required(self, tmp_path, env):
        argv = _argv(tmp_path, env)
        index = argv.index("-c")
        del argv[index : index + 2]
        args = cli.build_parser().parse_args(argv)
        with pytest.raises(ValidationError) as exc:
            datasource_cmd.validate_inputs(args)
        assert "ocpvirt_namespace" in str(exc.value)

    def test_run_imports_with_overrides(self, tmp_path, env, monkeypatch):
        captured = {}

        class FakeImporter:
            def __init__(self, api, config, name, source_url, **kwargs):
                captured.update(config=config, name=name, url=source_url, kwargs=kwargs)

            def run(self):
                captured["ran"] = True

        monkeypatch.setattr(datasource_cmd, "DataSourceImporter", FakeImporter)
        monkeypatch.setattr(
            datasource_cmd.KubeApi, "from_config", classmethod(lambda c, cfg: None)
        )
        argv = _argv(tmp_path, env, "-c", "storage_class=other-sc")
        code = datasource_cmd.run(cli.build_parser().parse_args(argv))
        assert code == 0
        assert captured["ran"]
        assert captured["config"].storage_class == "other-sc"
        assert captured["config"].namespace == "ns-one"
        assert captured["kwargs"] == {"artifactory_token": PLACEHOLDER_ART}

    def test_run_uses_namespace_storage_class_by_default(
        self, tmp_path, env, monkeypatch
    ):
        captured = {}

        class FakeImporter:
            def __init__(self, api, config, *args, **kwargs):
                captured["config"] = config

            def run(self):
                pass

        monkeypatch.setattr(datasource_cmd, "DataSourceImporter", FakeImporter)
        monkeypatch.setattr(
            datasource_cmd.KubeApi, "from_config", classmethod(lambda c, cfg: None)
        )
        code = datasource_cmd.run(cli.build_parser().parse_args(_argv(tmp_path, env)))
        assert code == 0
        assert captured["config"].storage_class == "ns-sc"

    def test_run_failure_exit_code(self, tmp_path, env, monkeypatch):
        class FailingImporter:
            def __init__(self, *args, **kwargs):
                pass

            def run(self):
                raise ProviderError("boom")

        monkeypatch.setattr(datasource_cmd, "DataSourceImporter", FailingImporter)
        monkeypatch.setattr(
            datasource_cmd.KubeApi, "from_config", classmethod(lambda c, cfg: None)
        )
        code = datasource_cmd.run(cli.build_parser().parse_args(_argv(tmp_path, env)))
        assert code == exit_codes.EXIT_FAILURE

    def test_run_validation_failure_exit_code(self, tmp_path, env):
        argv = _argv(tmp_path, env, "--provider", "ibmc")
        code = datasource_cmd.run(cli.build_parser().parse_args(argv))
        assert code == exit_codes.EXIT_USAGE
