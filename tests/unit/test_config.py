"""Tests for cephforge.core.config."""

import stat

import pytest
import yaml

from cephforge.core import config
from cephforge.core.exceptions import ValidationError

PUB_KEY = "ssh-rsa AAAAB3placeholder test@example"


def _conf(**cluster):
    return {
        "apiVersion": "cephforge.io/v1alpha1",
        "kind": "Topology",
        "metadata": {"name": "test"},
        "spec": {"ceph-cluster": [{"name": "ceph", **cluster}]},
    }


class TestResolveUseIpv6:
    @pytest.mark.parametrize("value", ["true", "TRUE", "1", "yes"])
    def test_true_values(self, value):
        assert config.resolve_use_ipv6({"use_ipv6": value}) is True

    @pytest.mark.parametrize("custom", [{}, {"use_ipv6": "false"}, {"use_ipv6": "0"}])
    def test_false_values(self, custom):
        assert config.resolve_use_ipv6(custom) is False


class TestProviderConfDir:
    @pytest.mark.parametrize("provider", ["ocpvirt", "ibmc"])
    def test_checkout_uses_repository_conf(self, provider):
        path = config.provider_conf_dir(provider)
        assert path.parts[-3:] == ("conf", "providers", provider)
        assert any(path.glob("*.yaml"))

    def test_installed_package_uses_packaged_conf(self, tmp_path, monkeypatch):
        """Without a repository ``conf/``, the copy inside the package is used."""
        package = tmp_path / "site-packages" / "cephforge"
        module = package / "core" / "config.py"
        module.parent.mkdir(parents=True)
        module.touch()
        monkeypatch.setattr(config, "__file__", str(module))
        assert config.provider_conf_dir("ocpvirt") == (
            package / "conf" / "providers" / "ocpvirt"
        )


class TestLoadYaml:
    def test_loads_mapping(self, tmp_path):
        path = tmp_path / "a.yaml"
        path.write_text("a: 1\n")
        assert config.load_yaml_mapping(path, "--x") == {"a": 1}

    def test_empty_file_is_empty_mapping(self, tmp_path):
        path = tmp_path / "a.yaml"
        path.write_text("")
        assert config.load_yaml_mapping(path, "--x") == {}

    def test_non_mapping_rejected(self, tmp_path):
        path = tmp_path / "a.yaml"
        path.write_text("- a\n- b\n")
        with pytest.raises(ValidationError, match="--x"):
            config.load_yaml_mapping(path, "--x")

    def test_unsafe_tags_rejected_without_content(self, tmp_path):
        path = tmp_path / "a.yaml"
        path.write_text("a: !!python/object/apply:os.system ['echo secret-value']\n")
        with pytest.raises(ValidationError) as err:
            config.load_yaml_file(path, "--x")
        assert "secret-value" not in str(err.value)

    def test_invalid_yaml_message_has_no_content(self, tmp_path):
        path = tmp_path / "a.yaml"
        path.write_text("password: [secret-value\n")
        with pytest.raises(ValidationError) as err:
            config.load_yaml_file(path, "--x")
        assert "secret-value" not in str(err.value)

    def test_invalid_utf8_is_a_validation_error(self, tmp_path):
        path = tmp_path / "a.yaml"
        path.write_bytes(b"password: \xff\xfe\n")
        with pytest.raises(ValidationError, match="--x"):
            config.load_yaml_file(path, "--x")

    def test_missing_file(self, tmp_path):
        with pytest.raises(ValidationError, match="--x"):
            config.load_yaml_file(tmp_path / "none.yaml", "--x")


class TestResolveConfigPath:
    @pytest.fixture(autouse=True)
    def home(self, tmp_path, monkeypatch):
        """Point ``~`` at an empty directory so the real home is never read."""
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv(config.ENV_CONFIG_VAR, raising=False)
        return home

    def test_cli_config_has_highest_precedence(self, tmp_path, home):
        cli = tmp_path / "cli.yaml"
        env = tmp_path / "env.yaml"
        cli.write_text("a: 1\n")
        env.write_text("a: 2\n")
        (home / ".cephforge.yaml").write_text("a: 3\n")
        resolved = config.resolve_config_path(cli, {config.ENV_CONFIG_VAR: str(env)})
        assert resolved == cli

    def test_env_var_used_without_cli_config(self, tmp_path, home):
        env = tmp_path / "env.yaml"
        env.write_text("a: 2\n")
        (home / ".cephforge.yaml").write_text("a: 3\n")
        resolved = config.resolve_config_path(None, {config.ENV_CONFIG_VAR: str(env)})
        assert resolved == env

    def test_environ_defaults_to_process_environment(self, tmp_path, monkeypatch):
        env = tmp_path / "env.yaml"
        env.write_text("a: 2\n")
        monkeypatch.setenv(config.ENV_CONFIG_VAR, str(env))
        assert config.resolve_config_path(None) == env

    def test_home_file_is_the_fallback(self, home):
        default = home / ".cephforge.yaml"
        default.write_text("a: 3\n")
        assert config.resolve_config_path(None, {}) == default

    def test_empty_env_var_falls_back_to_home_file(self, home):
        default = home / ".cephforge.yaml"
        default.write_text("a: 3\n")
        resolved = config.resolve_config_path(None, {config.ENV_CONFIG_VAR: ""})
        assert resolved == default

    def test_no_source_gives_none(self):
        assert config.resolve_config_path(None, {}) is None

    def test_missing_cli_config_is_rejected(self, tmp_path, home):
        (home / ".cephforge.yaml").write_text("a: 3\n")
        with pytest.raises(ValidationError, match="--config"):
            config.resolve_config_path(tmp_path / "none.yaml", {})

    def test_missing_cli_config_is_not_replaced_by_env_var(self, tmp_path):
        env = tmp_path / "env.yaml"
        env.write_text("a: 2\n")
        with pytest.raises(ValidationError, match="--config"):
            config.resolve_config_path(
                tmp_path / "none.yaml", {config.ENV_CONFIG_VAR: str(env)}
            )

    def test_missing_env_config_is_rejected(self, tmp_path, home):
        (home / ".cephforge.yaml").write_text("a: 3\n")
        environ = {config.ENV_CONFIG_VAR: str(tmp_path / "none.yaml")}
        with pytest.raises(ValidationError, match=config.ENV_CONFIG_VAR):
            config.resolve_config_path(None, environ)

    def test_directory_is_not_a_config_file(self, tmp_path):
        with pytest.raises(ValidationError, match="--config"):
            config.resolve_config_path(tmp_path, {})

    def test_empty_string_cli_config_is_rejected(self, home):
        (home / ".cephforge.yaml").write_text("a: 3\n")
        with pytest.raises(ValidationError, match="--config"):
            config.resolve_config_path("", {})


class TestDeepMerge:
    def test_nested_mappings_are_merged_key_by_key(self):
        base = {
            "provider": {"ocpvirt": {"server": "a", "token": "t"}, "ibmc": {"x": 1}}
        }
        overlay = {"provider": {"ocpvirt": {"token": "new"}}}
        assert config.deep_merge(base, overlay) == {
            "provider": {"ocpvirt": {"server": "a", "token": "new"}, "ibmc": {"x": 1}}
        }

    def test_overlay_adds_new_keys(self):
        assert config.deep_merge({"a": 1}, {"b": 2}) == {"a": 1, "b": 2}

    @pytest.mark.parametrize("value", ["text", 5, None, ["x"], True])
    def test_non_mapping_overlay_replaces_a_mapping(self, value):
        assert config.deep_merge({"a": {"b": 1}}, {"a": value}) == {"a": value}

    def test_mapping_overlay_replaces_a_scalar(self):
        assert config.deep_merge({"a": 1}, {"a": {"b": 2}}) == {"a": {"b": 2}}

    def test_lists_are_replaced_not_concatenated(self):
        assert config.deep_merge({"a": [1, 2]}, {"a": [3]}) == {"a": [3]}

    def test_empty_overlay_returns_a_copy_of_base(self):
        base = {"a": {"b": 1}}
        assert config.deep_merge(base, {}) == base

    def test_empty_base_returns_overlay_content(self):
        assert config.deep_merge({}, {"a": {"b": 1}}) == {"a": {"b": 1}}

    def test_both_empty(self):
        assert config.deep_merge({}, {}) == {}

    def test_inputs_are_not_modified(self):
        base = {"a": {"b": 1}}
        overlay = {"a": {"c": 2}}
        config.deep_merge(base, overlay)
        assert base == {"a": {"b": 1}}
        assert overlay == {"a": {"c": 2}}


class TestResolveMergedConfig:
    @pytest.fixture(autouse=True)
    def home(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv(config.ENV_CONFIG_VAR, raising=False)
        return home

    def test_nothing_given_gives_empty_mapping(self):
        assert config.resolve_merged_config() == {}

    def test_base_config_only(self, tmp_path):
        base = tmp_path / "base.yaml"
        base.write_text(yaml.safe_dump({"manifest": {"token": "t"}}))
        assert config.resolve_merged_config(base) == {"manifest": {"token": "t"}}

    def test_credentials_only(self, tmp_path):
        cred = tmp_path / "cred.yaml"
        cred.write_text(yaml.safe_dump({"provider": {"ibmc": {"api_key": "k"}}}))
        merged = config.resolve_merged_config(None, cred)
        assert merged == {"provider": {"ibmc": {"api_key": "k"}}}

    def test_credentials_overlay_the_base_config(self, tmp_path):
        base = tmp_path / "base.yaml"
        base.write_text(
            yaml.safe_dump(
                {
                    "provider": {"ocpvirt": {"server": "s", "token": "base"}},
                    "manifest": {"token": "m"},
                }
            )
        )
        cred = tmp_path / "cred.yaml"
        cred.write_text(
            yaml.safe_dump(
                {
                    "provider": {
                        "ocpvirt": {"token": "override"},
                        "ibmc": {"api_key": "k"},
                    }
                }
            )
        )
        assert config.resolve_merged_config(base, cred) == {
            "provider": {
                "ocpvirt": {"server": "s", "token": "override"},
                "ibmc": {"api_key": "k"},
            },
            "manifest": {"token": "m"},
        }

    def test_env_config_is_the_base(self, tmp_path):
        base = tmp_path / "env.yaml"
        base.write_text("a: 1\n")
        cred = tmp_path / "cred.yaml"
        cred.write_text("b: 2\n")
        merged = config.resolve_merged_config(
            None, cred, {config.ENV_CONFIG_VAR: str(base)}
        )
        assert merged == {"a": 1, "b": 2}

    def test_home_config_is_the_base(self, home, tmp_path):
        (home / ".cephforge.yaml").write_text("a: 1\n")
        cred = tmp_path / "cred.yaml"
        cred.write_text("a: 2\n")
        assert config.resolve_merged_config(None, cred, {}) == {"a": 2}

    def test_empty_credentials_file_keeps_base(self, tmp_path):
        base = tmp_path / "base.yaml"
        base.write_text("a: 1\n")
        cred = tmp_path / "cred.yaml"
        cred.write_text("")
        assert config.resolve_merged_config(base, cred) == {"a": 1}

    def test_missing_config_is_rejected(self, tmp_path):
        with pytest.raises(ValidationError, match="--config"):
            config.resolve_merged_config(tmp_path / "none.yaml")

    def test_missing_credentials_file_is_rejected(self, tmp_path):
        with pytest.raises(ValidationError, match="--credentials"):
            config.resolve_merged_config(None, tmp_path / "none.yaml")

    def test_non_mapping_credentials_rejected(self, tmp_path):
        cred = tmp_path / "cred.yaml"
        cred.write_text("- a\n")
        with pytest.raises(ValidationError, match="--credentials"):
            config.resolve_merged_config(None, cred)

    def test_non_mapping_config_rejected(self, tmp_path):
        base = tmp_path / "base.yaml"
        base.write_text("- a\n")
        with pytest.raises(ValidationError, match="--config"):
            config.resolve_merged_config(base)


class TestRunInputs:
    def test_config_and_credentials_are_optional(self, tmp_path):
        inputs = config.RunInputs(provider="ibmc", topology=tmp_path, env="e")
        assert inputs.config is None
        assert inputs.credentials is None

    def test_config_and_credentials_are_stored(self, tmp_path):
        inputs = config.RunInputs(
            provider="ibmc",
            topology=tmp_path,
            env="e",
            config=tmp_path / "c.yaml",
            credentials=tmp_path / "k.yaml",
        )
        assert inputs.config == tmp_path / "c.yaml"
        assert inputs.credentials == tmp_path / "k.yaml"


class TestPrepareRunConfig:
    @pytest.fixture(autouse=True)
    def home(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv(config.ENV_CONFIG_VAR, raising=False)
        return home

    @staticmethod
    def _inputs(tmp_path, **kwargs):
        topology = tmp_path / "topology.yaml"
        topology.write_text(yaml.safe_dump(_conf(nodes={"node1": {"role": ["mon"]}})))
        os_conf = tmp_path / "os-conf.yaml"
        os_conf.write_text(
            yaml.safe_dump({"instance": {"create": {"image-name": "rhel-9"}}})
        )
        return config.RunInputs(
            provider="ibmc",
            topology=topology,
            env="env",
            os_conf=os_conf,
            **kwargs,
        )

    def test_runs_without_config_or_credentials(self, tmp_path):
        prepared = config.prepare_run(self._inputs(tmp_path), tmp_path)
        assert prepared.credentials == {}

    def test_merges_config_and_credentials(self, tmp_path):
        base = tmp_path / "base.yaml"
        base.write_text(yaml.safe_dump({"provider": {"ibmc": {"api_key": "a"}}}))
        cred = tmp_path / "cred.yaml"
        cred.write_text(yaml.safe_dump({"provider": {"ibmc": {"api_key": "b"}}}))
        inputs = self._inputs(tmp_path, config=base, credentials=cred)
        prepared = config.prepare_run(inputs, tmp_path)
        assert prepared.credentials == {"provider": {"ibmc": {"api_key": "b"}}}

    def test_uses_home_config_when_nothing_is_given(self, tmp_path, home):
        (home / ".cephforge.yaml").write_text(
            yaml.safe_dump({"provider": {"ibmc": {"api_key": "h"}}})
        )
        prepared = config.prepare_run(self._inputs(tmp_path), tmp_path)
        assert prepared.credentials == {"provider": {"ibmc": {"api_key": "h"}}}

    def test_topology_run_merges_config_and_credentials(self, tmp_path):
        base = tmp_path / "base.yaml"
        base.write_text(yaml.safe_dump({"a": {"b": 1}}))
        cred = tmp_path / "cred.yaml"
        cred.write_text(yaml.safe_dump({"a": {"c": 2}}))
        inputs = self._inputs(tmp_path, config=base, credentials=cred)
        prepared = config.prepare_topology_run(inputs, tmp_path)
        assert prepared.credentials == {"a": {"b": 1, "c": 2}}

    def test_missing_config_is_rejected(self, tmp_path):
        inputs = self._inputs(tmp_path, config=tmp_path / "none.yaml")
        with pytest.raises(ValidationError, match="--config"):
            config.prepare_run(inputs, tmp_path)


class TestValidateConf:
    def test_valid_nodeN_keys(self):
        config.validate_conf(
            _conf(nodes={"node1": {"role": ["mon"]}, "node2": {"role": "osd"}})
        )

    def test_bad_nodes_must_be_mapping(self):
        with pytest.raises(ValidationError, match="mapping"):
            config.validate_conf(_conf(nodes=[{"role": ["mon"]}]))

    @pytest.mark.parametrize("nodes", ["", 0, None, {}])
    def test_nodes_must_be_non_empty_mapping(self, nodes):
        with pytest.raises(ValidationError):
            config.validate_conf(_conf(nodes=nodes))

    @pytest.mark.parametrize(
        "bad", [None, [], "x", {}, {"globals": []}, {"globals": {}}]
    )
    def test_bad_top_level(self, bad):
        with pytest.raises(ValidationError):
            config.validate_conf(bad)

    @pytest.mark.parametrize("cluster", ["x", {}, {"name": "c", "nodes": "x"}])
    def test_bad_cluster_entry(self, cluster):
        with pytest.raises(ValidationError):
            config.validate_conf(
                {
                    "apiVersion": "cephforge.io/v1alpha1",
                    "kind": "Topology",
                    "metadata": {"name": "test"},
                    "spec": {"ceph-cluster": [cluster]},
                }
            )

    def test_no_nodes(self):
        with pytest.raises(ValidationError, match="no nodes"):
            config.validate_conf(_conf(nodes={}))

    def test_node_must_be_mapping(self):
        with pytest.raises(ValidationError, match="mapping"):
            config.validate_conf(_conf(nodes={"node1": "x"}))

    def test_bad_role_type(self):
        with pytest.raises(ValidationError, match="role"):
            config.validate_conf(_conf(nodes={"node1": {"role": [1]}}))

    def test_valid_multisite(self):
        site = {"nodes": {"node1": {"role": ["mon"]}}}
        conf = {
            "apiVersion": "cephforge.io/v1alpha1",
            "kind": "Topology",
            "metadata": {"name": "multisite"},
            "spec": {
                "ceph-cluster": [
                    {"name": "pri", **site},
                    {"name": "sec", **site},
                ]
            },
        }
        config.validate_conf(conf)

    def test_multisite_needs_cluster_names(self):
        site = {"nodes": {"node1": {}}}
        with pytest.raises(ValidationError, match="name"):
            config.validate_conf(
                {
                    "apiVersion": "cephforge.io/v1alpha1",
                    "kind": "Topology",
                    "metadata": {"name": "multisite"},
                    "spec": {"ceph-cluster": [site, site]},
                }
            )

    @pytest.mark.parametrize("name", [None, "", 1])
    def test_multisite_name_must_be_a_string(self, name):
        good = {"name": "pri", "nodes": {"node1": {}}}
        bad = {"name": name, "nodes": {"node1": {}}}
        with pytest.raises(ValidationError, match="name"):
            config.validate_conf(
                {
                    "apiVersion": "cephforge.io/v1alpha1",
                    "kind": "Topology",
                    "metadata": {"name": "multisite"},
                    "spec": {"ceph-cluster": [good, bad]},
                }
            )

    def test_multisite_duplicate_cluster_names(self):
        site = {"name": "pri", "nodes": {"node1": {}}}
        with pytest.raises(ValidationError, match="more than once"):
            config.validate_conf(
                {
                    "apiVersion": "cephforge.io/v1alpha1",
                    "kind": "Topology",
                    "metadata": {"name": "multisite"},
                    "spec": {"ceph-cluster": [site, site]},
                }
            )

    def test_single_cluster_name_is_optional(self):
        config.validate_conf(
            {
                "apiVersion": "cephforge.io/v1alpha1",
                "kind": "Topology",
                "metadata": {"name": "single"},
                "spec": {"ceph-cluster": [{"nodes": {"node1": {}}}]},
            }
        )


def _vm_conf(**create):
    return {"instance": {"create": create or {"image-name": "img"}}}


class TestValidateVmConf:
    @pytest.mark.parametrize("cloud", ["ibmc", "ocpvirt"])
    def test_valid(self, cloud):
        inv = _vm_conf(**{"image-name": "img"})
        inv["instance"]["setup"] = "#cloud-config\nusers: []\n"
        config.validate_vm_conf(inv, cloud)

    def test_valid_image_name_mapping(self):
        inv = _vm_conf(**{"image-name": {"ibmc": "a", "ocpvirt": "b"}})
        config.validate_vm_conf(inv, "ibmc")

    def test_image_name_mapping_without_cloud(self):
        inv = _vm_conf(**{"image-name": {"ibmc": "a"}})
        with pytest.raises(ValidationError, match="no image for ocpvirt"):
            config.validate_vm_conf(inv, "ocpvirt")

    @pytest.mark.parametrize("bad", [None, [], "x", {}])
    def test_bad_top_level(self, bad):
        with pytest.raises(ValidationError, match="non-empty mapping"):
            config.validate_vm_conf(bad, "ibmc")

    @pytest.mark.parametrize("instance", [None, "x", []])
    def test_bad_instance(self, instance):
        with pytest.raises(ValidationError, match="instance section"):
            config.validate_vm_conf({"instance": instance}, "ibmc")

    @pytest.mark.parametrize("create", [None, {}, "x", []])
    def test_bad_create(self, create):
        with pytest.raises(ValidationError, match="create section"):
            config.validate_vm_conf({"instance": {"create": create}}, "ibmc")

    def test_setup_must_be_string(self):
        inv = _vm_conf()
        inv["instance"]["setup"] = {"users": []}
        with pytest.raises(ValidationError, match="must be a string"):
            config.validate_vm_conf(inv, "ibmc")

    def test_setup_invalid_yaml_has_no_content(self):
        inv = _vm_conf()
        inv["instance"]["setup"] = "password: [secret-value\n"
        with pytest.raises(ValidationError) as err:
            config.validate_vm_conf(inv, "ibmc")
        assert "secret-value" not in str(err.value)

    def test_setup_must_be_mapping(self):
        inv = _vm_conf()
        inv["instance"]["setup"] = "- a\n- b\n"
        with pytest.raises(ValidationError, match="cloud-config"):
            config.validate_vm_conf(inv, "ibmc")

    def test_image_name_wrong_type(self):
        with pytest.raises(ValidationError, match="image-name"):
            config.validate_vm_conf(_vm_conf(**{"image-name": 5}), "ibmc")

    @pytest.mark.parametrize("value", [1, "42"])
    def test_onecloud_numeric_ids(self, value):
        config.validate_vm_conf(_vm_conf(image_id=value, imageID=value), "onecloud")

    @pytest.mark.parametrize("value", ["abc", 1.5, True, [1]])
    def test_onecloud_non_numeric_id(self, value):
        with pytest.raises(ValidationError, match="numeric id"):
            config.validate_vm_conf(_vm_conf(image_id=value), "onecloud")

    def test_onecloud_ignores_image_name(self):
        config.validate_vm_conf(_vm_conf(**{"image-name": 5}), "onecloud")

    @pytest.mark.parametrize(
        ("cloud", "create"),
        [
            ("ibmc", {"image-name": 5}),
            ("ibmc", {"image-name": {"ocpvirt": "x"}}),
            ("onecloud", {"image_id": "abc"}),
            ("onecloud", {"imageID": True}),
        ],
    )
    def test_image_rules_can_be_skipped(self, cloud, create):
        config.validate_vm_conf(_vm_conf(**create), cloud, validate_image=False)

    def test_shape_rules_still_apply_without_image_rules(self):
        with pytest.raises(ValidationError, match="create section"):
            config.validate_vm_conf({"instance": {}}, "ibmc", validate_image=False)


class TestParseCustomConfig:
    def test_parses_pairs_and_keeps_extra_equals(self):
        result = config.parse_custom_config(["a=1", "b=x=y", "a=2", "c="])
        assert result == {"a": "2", "b": "x=y", "c": ""}

    def test_empty(self):
        assert config.parse_custom_config(None) == {}
        assert config.parse_custom_config([]) == {}

    @pytest.mark.parametrize("item", ["novalue", "=x", "bad key=1", "-k=1", "a/b=1"])
    def test_rejects_bad_format_without_echo(self, item):
        with pytest.raises(ValidationError) as err:
            config.parse_custom_config([item])
        assert item not in str(err.value)


class TestApplyImage:
    def test_image_name_for_non_onecloud(self):
        vm_conf = {"instance": {"create": {"image-name": "old"}}}
        config.apply_image(vm_conf, "ibmc", "rhel-96-server-amd64-kvm")
        assert vm_conf["instance"]["create"]["image-name"] == "rhel-96-server-amd64-kvm"

    def test_image_id_for_onecloud(self):
        vm_conf = {"instance": {"create": {"imageID": 1, "image_id": 2}}}
        config.apply_image(vm_conf, "onecloud", "536")
        assert vm_conf["instance"]["create"] == {"image_id": 536}

    @pytest.mark.parametrize("image", ["RHEL-9", "0", "000", "-1", "1.5", ""])
    def test_onecloud_requires_positive_numeric(self, image):
        vm_conf = {"instance": {"create": {"image_id": 2}}}
        with pytest.raises(ValidationError, match="positive numeric"):
            config.apply_image(vm_conf, "onecloud", image)
        assert vm_conf["instance"]["create"] == {"image_id": 2}

    @pytest.mark.parametrize(
        "vm_conf", [{}, {"instance": {}}, {"instance": {"create": {}}}]
    )
    def test_missing_create_section(self, vm_conf):
        with pytest.raises(ValidationError, match="create section"):
            config.apply_image(vm_conf, "ibmc", "x")


class TestPrepareRunImage:
    @staticmethod
    def _inputs(tmp_path, provider, create, image):
        topology = tmp_path / "topology.yaml"
        topology.write_text(yaml.safe_dump(_conf(nodes={"node1": {"role": ["mon"]}})))
        os_conf = tmp_path / "os-conf.yaml"
        os_conf.write_text(yaml.safe_dump({"instance": {"create": create}}))
        cred = tmp_path / "cred.yaml"
        cred.write_text("{}")
        return config.RunInputs(
            provider=provider,
            topology=topology,
            env="env",
            credentials=cred,
            os_conf=os_conf,
            image=image,
        )

    @pytest.mark.parametrize(
        ("provider", "create", "image", "key", "expected"),
        [
            ("ibmc", {"image-name": 5}, "rhel-9", "image-name", "rhel-9"),
            (
                "ibmc",
                {"image-name": {"ocpvirt": "x"}},
                "rhel-9",
                "image-name",
                "rhel-9",
            ),
            ("onecloud", {"image_id": "abc"}, "536", "image_id", 536),
            ("onecloud", {"imageID": True}, "536", "image_id", 536),
        ],
    )
    def test_image_replaces_an_invalid_image(
        self, tmp_path, provider, create, image, key, expected
    ):
        inputs = self._inputs(tmp_path, provider, create, image)
        prepared = config.prepare_run(inputs, tmp_path)
        assert prepared.os_conf["instance"]["create"][key] == expected

    @pytest.mark.parametrize(
        ("provider", "create"),
        [
            ("ibmc", {"image-name": 5}),
            ("onecloud", {"image_id": "abc"}),
        ],
    )
    def test_invalid_image_is_still_rejected_without_image(
        self, tmp_path, provider, create
    ):
        inputs = self._inputs(tmp_path, provider, create, None)
        with pytest.raises(ValidationError):
            config.prepare_run(inputs, tmp_path)

    def test_shape_errors_are_reported_with_image(self, tmp_path):
        inputs = self._inputs(tmp_path, "ibmc", {}, "rhel-9")
        with pytest.raises(ValidationError, match="create section"):
            config.prepare_run(inputs, tmp_path)


class TestConfigureSshUser:
    def test_authorizes_key_for_cephuser_and_root_idempotently(self):
        vm_conf = {"instance": {"setup": "#cloud-config\nusers:\n  - name: foo\n"}}

        config.configure_ssh_user(vm_conf, PUB_KEY)
        config.configure_ssh_user(vm_conf, PUB_KEY)

        assert vm_conf["instance"]["setup"].startswith("#cloud-config\n")
        cloud_config = yaml.safe_load(vm_conf["instance"]["setup"])
        users = {user["name"]: user for user in cloud_config["users"]}
        assert set(users) == {"foo", "cephuser", "root"}
        assert users["cephuser"]["ssh-authorized-keys"] == [PUB_KEY]
        assert users["cephuser"]["sudo"] == "ALL=(ALL) NOPASSWD:ALL"
        assert users["root"]["ssh-authorized-keys"] == [PUB_KEY]
        assert cloud_config["groups"] == ["cephuser"]
        assert cloud_config["disable_root"] is False

    def test_existing_entries_keep_other_keys(self):
        setup = "users:\n  - name: cephuser\n    ssh-authorized-keys: [old]\n"
        vm_conf = {"instance": {"setup": setup}}
        config.configure_ssh_user(vm_conf, PUB_KEY)
        users = {
            u["name"]: u for u in yaml.safe_load(vm_conf["instance"]["setup"])["users"]
        }
        assert users["cephuser"]["ssh-authorized-keys"] == ["old", PUB_KEY]

    def test_creates_instance_section(self):
        vm_conf = {}
        config.configure_ssh_user(vm_conf, PUB_KEY)
        assert "cephuser" in vm_conf["instance"]["setup"]

    def test_invalid_cloud_config_has_no_content(self):
        with pytest.raises(ValidationError) as err:
            config.configure_ssh_user(
                {"instance": {"setup": "a: [secret-value"}}, "key"
            )
        assert "secret-value" not in str(err.value)

    def test_non_mapping_cloud_config(self):
        with pytest.raises(ValidationError, match="cloud-config"):
            config.configure_ssh_user({"instance": {"setup": "- a"}}, "key")


class TestReadSshPubKey:
    def test_falls_back_to_private_key_counterpart(self, tmp_path):
        private = tmp_path / "id_test"
        private.write_text("private")
        (tmp_path / "id_test.pub").write_text(f"{PUB_KEY}\n")
        assert config.read_ssh_pub_key(str(private), None) == PUB_KEY

    def test_explicit_pub_key_wins(self, tmp_path):
        private = tmp_path / "id_test"
        private.write_text("private")
        (tmp_path / "id_test.pub").write_text("ssh-rsa other other\n")
        pub = tmp_path / "custom.pub"
        pub.write_text(PUB_KEY)
        assert config.read_ssh_pub_key(str(private), str(pub)) == PUB_KEY

    def test_pub_key_only(self, tmp_path):
        pub = tmp_path / "custom.pub"
        pub.write_text(PUB_KEY)
        assert config.read_ssh_pub_key(None, str(pub)) == PUB_KEY

    def test_tilde_is_expanded(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        (tmp_path / "k.pub").write_text(PUB_KEY)
        assert config.read_ssh_pub_key(None, "~/k.pub") == PUB_KEY

    def test_missing_private_key(self, tmp_path):
        with pytest.raises(ValidationError, match="--ssh-private-key"):
            config.read_ssh_pub_key(str(tmp_path / "none"), None)

    def test_missing_explicit_public_key(self, tmp_path):
        with pytest.raises(ValidationError, match="--ssh-pub-key"):
            config.read_ssh_pub_key(None, str(tmp_path / "none.pub"))

    def test_missing_public_key_counterpart(self, tmp_path):
        private = tmp_path / "id_test"
        private.write_text("private")
        with pytest.raises(ValidationError, match="public key"):
            config.read_ssh_pub_key(str(private), None)

    def test_no_key_at_all(self):
        with pytest.raises(ValidationError):
            config.read_ssh_pub_key(None, None)

    def test_empty_public_key(self, tmp_path):
        pub = tmp_path / "key.pub"
        pub.write_text("  \n")
        with pytest.raises(ValidationError, match="empty"):
            config.read_ssh_pub_key(None, str(pub))

    def test_private_key_given_as_public_key_is_not_echoed(self, tmp_path):
        pub = tmp_path / "key.pub"
        pub.write_text(
            "-----BEGIN OPENSSH PRIVATE KEY-----\nsecret-value\n"
            "-----END OPENSSH PRIVATE KEY-----\n"
        )
        with pytest.raises(ValidationError) as err:
            config.read_ssh_pub_key(None, str(pub))
        assert "secret-value" not in str(err.value)

    def test_multi_line_public_key_rejected(self, tmp_path):
        pub = tmp_path / "key.pub"
        pub.write_text(f"{PUB_KEY}\n{PUB_KEY}\n")
        with pytest.raises(ValidationError, match="single"):
            config.read_ssh_pub_key(None, str(pub))


class TestPrepareVmConfs:
    @staticmethod
    def _cluster_vm_conf(tmp_path):
        path = tmp_path / "cluster-inv.yaml"
        path.write_text(
            yaml.safe_dump({"instance": {"create": {"image-name": "old"}, "setup": ""}})
        )
        return str(path)

    def test_cluster_vm_conf_copy_written_privately(self, tmp_path):
        run_dir = tmp_path / "run"
        run_dir.mkdir()
        cluster_inv = self._cluster_vm_conf(tmp_path)
        conf = _conf(**{"vm-conf": cluster_inv})
        vm_conf = {"instance": {"create": {"image-name": "old"}}}

        written = config.prepare_vm_confs(
            conf, vm_conf, "ibmc", "img-1", PUB_KEY, run_dir
        )

        assert vm_conf["instance"]["create"]["image-name"] == "img-1"
        assert "cephuser" in vm_conf["instance"]["setup"]
        updated = conf["spec"]["ceph-cluster"][0]["vm-conf"]
        assert written == [run_dir / "vm-conf-0-cluster-inv.yaml"]
        assert updated == str(written[0])
        assert stat.S_IMODE(written[0].stat().st_mode) == 0o600
        content = yaml.safe_load(written[0].read_text())
        assert content["instance"]["create"]["image-name"] == "img-1"
        assert PUB_KEY in content["instance"]["setup"]
        # the original file is left untouched
        assert (
            yaml.safe_load(open(cluster_inv))["instance"]["create"]["image-name"]
            == "old"
        )

    def test_existing_copy_is_made_private(self, tmp_path):
        run_dir = tmp_path / "run"
        run_dir.mkdir()
        existing = run_dir / "vm-conf-0-cluster-inv.yaml"
        existing.write_text("old")
        existing.chmod(0o644)
        conf = _conf(**{"vm-conf": self._cluster_vm_conf(tmp_path)})

        config.prepare_vm_confs(
            conf, {"instance": {"create": {"a": 1}}}, "ibmc", "img", None, run_dir
        )

        assert stat.S_IMODE(existing.stat().st_mode) == 0o600

    def test_no_overrides_leaves_conf_untouched(self, tmp_path):
        cluster_inv = self._cluster_vm_conf(tmp_path)
        conf = _conf(**{"vm-conf": cluster_inv})
        assert config.prepare_vm_confs(conf, {}, "ibmc", None, None, tmp_path) == []
        assert conf["spec"]["ceph-cluster"][0]["vm-conf"] == cluster_inv

    def test_clusters_without_vm_conf_are_skipped(self, tmp_path):
        conf = _conf()
        vm_conf = {"instance": {"create": {"image-name": "old"}}}
        assert (
            config.prepare_vm_confs(conf, vm_conf, "ibmc", "img", None, tmp_path) == []
        )

    def test_missing_cluster_vm_conf(self, tmp_path):
        conf = _conf(**{"vm-conf": str(tmp_path / "none.yaml")})
        vm_conf = {"instance": {"create": {"image-name": "old"}}}
        with pytest.raises(ValidationError, match="VM configuration"):
            config.prepare_vm_confs(conf, vm_conf, "ibmc", "img", None, tmp_path)

    def test_unwritable_run_dir(self, tmp_path):
        conf = _conf(**{"vm-conf": self._cluster_vm_conf(tmp_path)})
        vm_conf = {"instance": {"create": {"image-name": "old"}}}
        with pytest.raises(ValidationError, match="Unable to write"):
            config.prepare_vm_confs(
                conf, vm_conf, "ibmc", "img", None, tmp_path / "missing"
            )
