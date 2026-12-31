"""Shared fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest

from agentlanes import _bridge, _config, _ssh


@pytest.fixture(autouse=True)
def ssh_config(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An ssh config of the test's own, absent until written: never this machine's aliases."""
    config = tmp_path_factory.mktemp("ssh") / "config"
    monkeypatch.setattr(_ssh, "CONFIG", config)
    monkeypatch.setattr(_bridge, "FLEET", config.with_name("fleet.json"))  # nor its bridge
    monkeypatch.setattr(_config, "PATH", config.with_name("config.toml"))  # nor its settings
    return config
