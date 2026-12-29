"""The templates under templates/ and the package map stay in step with
the code they describe."""

import ast
import re
from pathlib import Path

import pytest
import yaml

from cephforge.core import config

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = REPO_ROOT / "templates"
TOPOLOGY_TEMPLATE = TEMPLATES / "topologies" / "topology.yaml"
PACKAGE = REPO_ROOT / "cephforge"
PACKAGE_README = PACKAGE / "README.md"

# The layering of cephforge/README.md: what each package may import of the
# package. Dependencies only point down, never sideways, never back up.
ALLOWED_IMPORTS = {
    "core": set(),
    "manifest": {"core"},
    "providers": {"core"},
    "cluster": {"core", "providers", "manifest"},
    "cli": {"core", "providers", "manifest", "cluster"},
}


def load(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _packages():
    """Return the names of the sub-packages of ``cephforge/``."""
    return {
        path.name
        for path in PACKAGE.iterdir()
        if path.is_dir() and (path / "__init__.py").is_file()
    }


def _named_in_readme():
    """Return the packages listed in the table of the package README."""
    text = PACKAGE_README.read_text(encoding="utf-8")
    return set(re.findall(r"^\| `([a-z_]+)/` \|", text, re.MULTILINE))


def test_package_readme_names_every_package():
    missing = _packages() - _named_in_readme()
    assert not missing, f"not described in cephforge/README.md: {sorted(missing)}"


def test_package_readme_names_no_unknown_package():
    # A package that is only planned belongs in the prose, not the table.
    unknown = _named_in_readme() - _packages()
    assert not unknown, f"cephforge/README.md names what does not exist: {unknown}"


def _imported_packages(path):
    """Return the ``cephforge`` sub-packages that ``path`` imports.

    Covers ``import cephforge.<pkg>``, ``from cephforge.<pkg> import x``,
    ``from cephforge import <pkg>`` and relative imports, by resolving
    every import to its absolute module name.
    """
    # The package containing the file, for both a module and an __init__.
    package = path.relative_to(REPO_ROOT).with_suffix("").parts[:-1]
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found = set()
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative: one level is the containing package
                base = package[: len(package) - node.level + 1]
                prefix = ".".join([*base, node.module] if node.module else base)
            else:
                prefix = node.module or ""
            names = [prefix] + [f"{prefix}.{alias.name}" for alias in node.names]
        for name in names:
            parts = name.split(".")
            if parts[0] == "cephforge" and len(parts) > 1:
                found.add(parts[1])
    return found


def test_the_layering_covers_every_package():
    # A new package must be given a row in ALLOWED_IMPORTS and in the
    # README, so that it cannot quietly sit outside the rule.
    assert set(ALLOWED_IMPORTS) == _packages()


@pytest.mark.parametrize("package", sorted(ALLOWED_IMPORTS))
def test_package_imports_only_what_the_layering_allows(package):
    allowed = ALLOWED_IMPORTS[package] | {package}
    for path in (PACKAGE / package).rglob("*.py"):
        violations = _imported_packages(path) - allowed
        assert not violations, (
            f"{path.relative_to(REPO_ROOT)} imports {sorted(violations)}, "
            f"which {package}/ may not: see cephforge/README.md."
        )


def test_no_provider_imports_another_provider():
    providers = {
        path.name
        for path in (PACKAGE / "providers").iterdir()
        if path.is_dir() and (path / "__init__.py").is_file()
    }
    assert providers, "no provider packages found"
    for provider in sorted(providers):
        for path in (PACKAGE / "providers" / provider).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            for other in providers - {provider}:
                assert f"cephforge.providers.{other}" not in text, (
                    f"{path.relative_to(REPO_ROOT)} imports the {other} provider."
                )


def test_every_template_directory_has_a_readme():
    directories = [path for path in TEMPLATES.iterdir() if path.is_dir()]
    assert directories
    for directory in directories:
        assert (directory / "README.md").is_file()


def test_topology_template_is_valid():
    config.validate_conf(load(TOPOLOGY_TEMPLATE))


def test_topology_template_is_not_a_shipped_topology():
    # Files below topologies/ are validated per provider and listed in the
    # README; the template is a starting point, not a shipped topology.
    assert not (REPO_ROOT / "topologies" / "topology.yaml").exists()


def _scalar_values(node):
    """Yield every scalar value of a parsed YAML document."""
    if isinstance(node, dict):
        for value in node.values():
            yield from _scalar_values(value)
    elif isinstance(node, list):
        for value in node:
            yield from _scalar_values(value)
    else:
        yield node


def test_topology_template_holds_no_build_or_platform_values():
    # Check the values, not the keys or the comments: a key may well be
    # named after one of these words, a value in a topology may not be.
    values = [str(value).lower() for value in _scalar_values(load(TOPOLOGY_TEMPLATE))]
    for forbidden in ("password", "registry", "quay.io", "http://", "https://"):
        found = [value for value in values if forbidden in value]
        assert not found, f"{forbidden!r} in {found}"
