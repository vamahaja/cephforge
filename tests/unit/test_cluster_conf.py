"""Tests for cephforge.core.cluster_conf."""

import logging
import os
import stat

import pytest
import yaml

from cephforge.core import cluster_conf as cc
from cephforge.core.exceptions import CephForgeError, NodeError, ValidationError
from cephforge.core.models import Cluster, ClusterNode


class DiskNode(ClusterNode):
    """ClusterNode whose data disks come from the ``disks`` attribute."""

    disks = None
    disk_error = None

    def get_data_disks(self):
        if self.disk_error:
            raise self.disk_error
        return list(self.disks or [])


def make_node(
    node_id="node1",
    roles=("mon",),
    volumes=0,
    subnet="10.1.0.0/24",
    key="/keys/id_test",
    disks=None,
    ip="10.1.0.5",
):
    node = DiskNode(
        node_id,
        f"{node_id}.example.com",
        ip,
        "cephuser",
        ipv4_subnet=subnet,
        roles=list(roles),
        no_of_volumes=volumes,
        private_key_path=key,
    )
    node.disks = disks
    return node


def builder(**kw):
    return cc.ClusterConfBuilder("RUN123", "ibmc", "my-vms", **kw)


class TestCaptureVolumes:
    def test_no_expected_volumes_skips_ssh(self):
        node = make_node(volumes=0)
        node.disk_error = AssertionError("must not be read")
        assert cc.capture_volumes(node) == []

    def test_returns_disks(self):
        node = make_node(volumes=2, disks=["/dev/vdb", "/dev/vdc"])
        assert cc.capture_volumes(node) == ["/dev/vdb", "/dev/vdc"]

    def test_missing_volumes_raise(self):
        node = make_node(volumes=2, disks=[])
        with pytest.raises(NodeError, match="should have 2 data volume"):
            cc.capture_volumes(node)

    def test_count_mismatch_warns(self, caplog):
        node = make_node(volumes=3, disks=["/dev/vdb"])
        with caplog.at_level(logging.WARNING, logger="cephforge"):
            assert cc.capture_volumes(node) == ["/dev/vdb"]
        assert "1 data disk(s) found, 3 volume(s) expected" in caplog.text


class TestBuild:
    def test_entry_shape(self):
        node = make_node(roles=("mon", "mgr"), volumes=1, disks=["/dev/vdb"])
        conf = builder().build([Cluster("ceph", [node])])

        assert conf == {
            "apiVersion": "cephforge.io/v1alpha1",
            "kind": "ClusterConfig",
            "metadata": {
                "name": "my-vms",
                "run-id": "RUN123",
                "provider": "ibmc",
                "env": "my-vms",
            },
            "spec": {
                "ceph-cluster": [
                    {
                        "name": "ceph",
                        "networks": {"public": ["10.1.0.0/24"]},
                        "nodes": {
                            "node1": {
                                "hostname": "node1.example.com",
                                "ip": "10.1.0.5",
                                "role": ["mon", "mgr"],
                                "root-private-key": "/keys/id_test",
                                "volumes": ["/dev/vdb"],
                            }
                        },
                    }
                ]
            },
        }

    def test_pool_dropped_and_roles_unique(self):
        node = make_node(roles=())
        assert "pool" in node.roles
        node.roles._roles.extend(["mon", "mon"])
        entry = builder().build([Cluster("c", [node])])["spec"]["ceph-cluster"][0]
        assert entry["nodes"]["node1"]["role"] == ["mon"]

    def test_node_without_roles_has_empty_role_list(self):
        node = make_node(roles=())
        entry = builder().build([Cluster("c", [node])])["spec"]["ceph-cluster"][0]
        assert entry["nodes"]["node1"]["role"] == []

    def test_no_volumes_key_without_disks(self):
        node = make_node(volumes=0)
        entry = builder().build([Cluster("c", [node])])["spec"]["ceph-cluster"][0]
        assert "volumes" not in entry["nodes"]["node1"]

    def test_unique_subnets_in_order(self):
        nodes = [
            make_node("node1", subnet="10.1.0.0/24"),
            make_node("node2", subnet="10.1.0.0/24", ip="10.1.0.6"),
            make_node("node3", subnet="10.2.0.0/24", ip="10.2.0.7"),
        ]
        conf = builder().build([Cluster("c", nodes)])
        public = conf["spec"]["ceph-cluster"][0]["networks"]["public"]
        assert public == ["10.1.0.0/24", "10.2.0.0/24"]

    def test_several_subnets_warn(self, caplog):
        nodes = [
            make_node("node1", subnet="10.1.0.0/24"),
            make_node("node2", subnet="10.2.0.0/24", ip="10.2.0.7"),
        ]
        with caplog.at_level(logging.WARNING, logger="cephforge"):
            builder().build([Cluster("c", nodes)])
        assert "several subnets" in caplog.text

    def test_no_subnet_raises(self):
        node = make_node(subnet=None)
        with pytest.raises(ValidationError, match="networks.public"):
            builder().build([Cluster("c", [node])])

    def test_missing_key_path_raises_and_mentions_kept_systems(self):
        node = make_node(key="")
        with pytest.raises(ValidationError) as exc:
            builder().build([Cluster("c", [node])])
        message = str(exc.value)
        assert "root-private-key" in message
        assert "RUN123" in message and "not deleted" in message

    def test_key_check_happens_before_disks_are_read(self):
        node = make_node(volumes=1, key="")
        node.disk_error = AssertionError("must not be read")
        with pytest.raises(ValidationError):
            builder().build([Cluster("c", [node])])

    def test_volume_failures_are_aggregated(self):
        nodes = [
            make_node("node1", volumes=1, disks=[]),
            make_node("node2", volumes=1, disks=[], ip="10.1.0.6"),
        ]
        with pytest.raises(NodeError) as exc:
            builder().build([Cluster("c", nodes)])
        assert "2 of 2 nodes" in str(exc.value)

    def test_multiple_clusters(self):
        clusters = [
            Cluster("a", [make_node("node1")]),
            Cluster("b", [make_node("node1", subnet="10.9.0.0/24")]),
        ]
        conf = builder().build(clusters)
        assert [c["name"] for c in conf["spec"]["ceph-cluster"]] == ["a", "b"]
        assert conf["spec"]["ceph-cluster"][1]["networks"]["public"] == ["10.9.0.0/24"]

    def test_same_node_id_in_two_clusters_keeps_volumes_apart(self):
        clusters = [
            Cluster("a", [make_node("node1", volumes=1, disks=["/dev/vdb"])]),
            Cluster("b", [make_node("node1", volumes=1, disks=["/dev/vdc"])]),
        ]
        conf = builder().build(clusters)
        vols = [c["nodes"]["node1"]["volumes"] for c in conf["spec"]["ceph-cluster"]]
        assert vols == [["/dev/vdb"], ["/dev/vdc"]]

    def test_ipv6_address_and_subnet_are_used(self):
        node = ClusterNode(
            "node1",
            "h",
            "10.0.0.1",
            "cephuser",
            ipv4_subnet="10.0.0.0/24",
            ipv6_address="fd00::5",
            ipv6_subnet="fd00::/64",
            use_ipv6=True,
            roles=["mon"],
            private_key_path="/k",
        )
        entry = builder().build([Cluster("c", [node], use_ipv6=True)])["spec"][
            "ceph-cluster"
        ][0]
        assert entry["nodes"]["node1"]["ip"] == "fd00::5"
        assert entry["networks"]["public"] == ["fd00::/64"]

    def test_output_is_plain_yaml_safe_data(self):
        node = make_node(volumes=1, disks=["/dev/vdb"])
        conf = builder().build([Cluster("c", [node])])
        assert yaml.safe_load(yaml.safe_dump(conf)) == conf

    def test_conf_contains_no_key_content(self, tmp_path):
        key = tmp_path / "id"
        key.write_text("PRIVATE-KEY-CONTENT")
        node = make_node(key=str(key))
        text = yaml.safe_dump(builder().build([Cluster("c", [node])]))
        assert str(key) in text and "PRIVATE-KEY-CONTENT" not in text


class TestHeader:
    def test_header(self):
        header = cc.cluster_conf_header("AB12CD", "ocpvirt", "my-vms")
        assert header.startswith("# Generated by cephforge (run id AB12CD")
        assert "provider ocpvirt, env my-vms" in header
        assert all(line.startswith("#") for line in header.splitlines())

    def test_header_cannot_inject_lines(self):
        header = cc.cluster_conf_header("A\nB", "c", "x\ny: 1")
        assert len(header.splitlines()) == 1

    def test_builder_header(self):
        assert builder().header() == cc.cluster_conf_header("RUN123", "ibmc", "my-vms")


class TestWrite:
    CONF = {"globals": [{"ceph-cluster": {"name": "c", "nodes": []}}]}

    def test_writes_header_and_yaml(self, tmp_path):
        target = tmp_path / "out.yaml"
        cc.write_cluster_conf(self.CONF, target, "# hello\n")
        text = target.read_text()
        assert text.startswith("# hello\n")
        assert yaml.safe_load(text) == self.CONF

    def test_default_header(self, tmp_path):
        target = tmp_path / "out.yaml"
        cc.write_cluster_conf(self.CONF, target)
        assert target.read_text().startswith("# Generated by cephforge")

    def test_mode_is_0600(self, tmp_path):
        target = tmp_path / "out.yaml"
        cc.write_cluster_conf(self.CONF, target)
        assert stat.S_IMODE(target.stat().st_mode) == 0o600

    def test_replaces_existing_file_with_mode_0600(self, tmp_path):
        target = tmp_path / "out.yaml"
        target.write_text("old")
        os.chmod(target, 0o644)
        cc.write_cluster_conf(self.CONF, target)
        assert "old" not in target.read_text()
        assert stat.S_IMODE(target.stat().st_mode) == 0o600

    def test_creates_parent_directories(self, tmp_path):
        target = tmp_path / "a" / "b" / "out.yaml"
        cc.write_cluster_conf(self.CONF, target)
        assert target.is_file()

    def test_no_temp_file_left(self, tmp_path):
        cc.write_cluster_conf(self.CONF, tmp_path / "out.yaml")
        assert [p.name for p in tmp_path.iterdir()] == ["out.yaml"]

    def test_failed_write_keeps_old_file_and_cleans_up(self, tmp_path, monkeypatch):
        target = tmp_path / "out.yaml"
        target.write_text("old")

        def boom(*args, **kwargs):
            raise yaml.YAMLError("nope")

        monkeypatch.setattr(cc.yaml, "safe_dump", boom)
        with pytest.raises(CephForgeError, match="Unable to write"):
            cc.write_cluster_conf(self.CONF, target)
        assert target.read_text() == "old"
        assert [p.name for p in tmp_path.iterdir()] == ["out.yaml"]

    def test_os_error_is_wrapped_without_path(self, tmp_path, monkeypatch):
        def boom(*args, **kwargs):
            raise OSError(13, "denied /secret/path")

        monkeypatch.setattr(cc.os, "replace", boom)
        with pytest.raises(CephForgeError) as exc:
            cc.write_cluster_conf(self.CONF, tmp_path / "out.yaml")
        assert "/secret/path" not in str(exc.value)
        assert list(tmp_path.iterdir()) == []

    def test_refuses_protected_file(self, tmp_path):
        protected = tmp_path / "cluster.yaml"
        protected.write_text("keep")
        with pytest.raises(ValidationError, match="input files"):
            cc.write_cluster_conf(self.CONF, protected, protected=[protected])
        assert protected.read_text() == "keep"

    def test_refuses_protected_file_through_symlink(self, tmp_path):
        protected = tmp_path / "cluster.yaml"
        protected.write_text("keep")
        link = tmp_path / "link.yaml"
        link.symlink_to(protected)
        with pytest.raises(ValidationError):
            cc.write_cluster_conf(self.CONF, link, protected=[protected])
        assert protected.read_text() == "keep"

    def test_refuses_directory(self, tmp_path):
        with pytest.raises(ValidationError, match="file path"):
            cc.write_cluster_conf(self.CONF, tmp_path)

    def test_builder_write_uses_header(self, tmp_path):
        target = tmp_path / "out.yaml"
        builder().write(self.CONF, target)
        assert "run id RUN123" in target.read_text()
