"""Tests for cephforge.cluster.validate (commands run on fake nodes)."""

import json

import pytest

from cephforge.cluster import validate as v
from cephforge.cluster.options import BootstrapOptions
from cephforge.core.exceptions import NodeError
from tests.unit.cluster_fakes import FakeExec, make_cluster

ALL = list(v.CORE_SERVICES) + list(v.MONITORING_SERVICES)


def orch_ls(*services):
    return json.dumps([{"service_type": name} for name in services])


def options(cluster, **kw):
    installer = cluster.get_node_by_id("node1")
    return BootstrapOptions(installer=installer, mon_ip_node=installer, **kw)


class Cephadm:
    """Answers the ``ceph`` commands of the validation; settable per test."""

    def __init__(self):
        self.orch = orch_ls(*ALL)
        self.fsid = "fsid-1\n"
        self.mgr = json.dumps({"dashboard": "https://node1:8443/"})
        self.fail = ()
        self.files_ok = True

    def __call__(self, node, cmd):
        if cmd.startswith("test -r"):
            return "", "", 0 if self.files_ok else 1
        if any(text in cmd for text in self.fail):
            return "", "boom", 1
        if "orch ls" in cmd:
            return self.orch, "", 0
        if "ceph fsid" in cmd:
            return self.fsid, "", 0
        if "mgr services" in cmd:
            return self.mgr, "", 0
        return "", "", 0


@pytest.fixture
def ceph(monkeypatch):
    answers = Cephadm()
    fake = FakeExec().install(monkeypatch)
    fake.handlers.append(answers)
    answers.exec = fake
    return answers


def validate(cluster, opts, attempts=3):
    sleeps = []
    v.validate_cluster(cluster, opts, sleeps.append, attempts, 5)
    return sleeps


class TestParsing:
    def test_expected_services(self):
        cluster = make_cluster()
        assert v.expected_services(options(cluster)) == ALL
        assert v.expected_services(options(cluster, skip_monitoring_stack=True)) == [
            "mon",
            "mgr",
            "crash",
        ]
        assert v.expected_services(options(cluster, orphan_initial_daemons=True)) == []

    def test_missing_services(self):
        assert v.missing_services(orch_ls("mon", "mgr"), ["mon", "crash"]) == ["crash"]

    @pytest.mark.parametrize("text", ["", "not json", "{}", '"x"'])
    def test_orch_ls_must_be_a_json_list(self, text):
        with pytest.raises(NodeError, match="JSON list"):
            v.missing_services(text, ["mon"])

    def test_dashboard_port(self):
        assert v.dashboard_port('{"dashboard": "https://h:9000/"}') == 9000
        assert v.dashboard_port('{"dashboard": "https://h/"}') is None
        assert v.dashboard_port("{}") is None
        assert v.dashboard_port("nope") is None
        assert v.dashboard_port('{"dashboard": "https://h:99999999/"}') is None


class TestValidateCluster:
    def test_success(self, ceph):
        cluster = make_cluster()
        assert validate(cluster, options(cluster)) == []

    def test_files_are_checked_on_every_node_and_the_log_on_the_installer(self, ceph):
        cluster = make_cluster()
        validate(cluster, options(cluster))
        checks = ceph.exec.matching("test -r")
        assert sorted(nid for nid, _ in checks) == ["node1", "node2", "node3"]
        assert [nid for nid, cmd in checks if v.CEPHADM_LOG in cmd] == ["node1"]

    def test_missing_files(self, ceph):
        ceph.files_ok = False
        cluster = make_cluster()
        with pytest.raises(NodeError, match="Validation of cluster ceph failed"):
            validate(cluster, options(cluster))

    def test_missing_service_is_retried_then_reported(self, ceph):
        ceph.orch = orch_ls("mon", "mgr")
        cluster = make_cluster()
        sleeps = []
        with pytest.raises(NodeError) as exc:
            v.validate_cluster(cluster, options(cluster), sleeps.append, 3, 5)
        assert "crash" in str(exc.value) and "grafana" in str(exc.value)
        assert sleeps == [5, 5]

    def test_a_service_that_appears_later_passes(self, ceph):
        cluster = make_cluster()
        answers = iter([orch_ls("mon"), orch_ls(*ALL)])
        ceph.exec.handlers.insert(
            0,
            lambda node, cmd: (next(answers), "", 0) if "orch ls" in cmd else None,
        )
        assert validate(cluster, options(cluster)) == [5]

    def test_fsid(self, ceph):
        cluster = make_cluster()
        validate(cluster, options(cluster, fsid="fsid-1"))
        with pytest.raises(NodeError, match="fsid"):
            validate(cluster, options(cluster, fsid="other"))

    def test_dashboard_port(self, ceph):
        cluster = make_cluster()
        validate(cluster, options(cluster, ssl_dashboard_port=8443))
        with pytest.raises(NodeError, match="requested port"):
            validate(cluster, options(cluster, ssl_dashboard_port=9000))

    def test_dashboard_not_served(self, ceph):
        ceph.mgr = "{}"
        cluster = make_cluster()
        with pytest.raises(NodeError, match="not served"):
            validate(cluster, options(cluster))

    def test_skipped_dashboard_is_not_checked(self, ceph):
        ceph.mgr = "{}"
        cluster = make_cluster()
        validate(cluster, options(cluster, skip_dashboard=True))
        assert not ceph.exec.matching("mgr services")

    def test_dashboard_user_is_checked(self, ceph):
        cluster = make_cluster()
        validate(cluster, options(cluster, initial_dashboard_user="qe"))
        assert ceph.exec.matching("dashboard ac-user-show qe")
        ceph.fail = ("ac-user-show",)
        with pytest.raises(NodeError, match="ac-user-show"):
            validate(cluster, options(cluster))

    def test_orphan_initial_daemons_expect_no_services(self, ceph):
        ceph.orch = orch_ls()
        cluster = make_cluster()
        validate(cluster, options(cluster, orphan_initial_daemons=True))
        assert not ceph.exec.matching("orch ls")

    def test_password_is_never_in_the_error(self, ceph):
        ceph.fail = ("orch ls",)
        cluster = make_cluster()
        opts = options(cluster, initial_dashboard_password="s3cr3t")
        with pytest.raises(NodeError) as exc:
            validate(cluster, opts)
        assert "s3cr3t" not in str(exc.value)
