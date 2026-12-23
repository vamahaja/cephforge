"""Shared fixtures for the unit tests."""

import pytest

from cephforge.core.config import ENV_CONFIG_VAR


@pytest.fixture(autouse=True)
def _isolate_user_config(tmp_path_factory, monkeypatch):
    """Never read the real ``CEPHFORGE_CONFIG`` or ``~/.cephforge.yaml``."""
    monkeypatch.delenv(ENV_CONFIG_VAR, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
