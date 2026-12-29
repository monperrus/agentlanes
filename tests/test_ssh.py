"""Fleet host name → what to give ssh."""

from __future__ import annotations

from pathlib import Path

import pytest

from agentlanes import _ssh
from agentlanes._hosts import on_host
from agentlanes._tmux import Pane, type_argv


@pytest.mark.parametrize(("config", "expected"), [
    ("Host hazelbranch-robert hazelbranch\n", "hazelbranch"),  # named as is
    ("Host hazelbranch-ci\nHost hazelbranch-robert\n", "hazelbranch-robert"),  # this login's
    ("host hazelbranch-ci\n", "hazelbranch-ci"),  # the only one
    ("Host hazelbranch-a\nHost hazelbranch-b\n", "hazelbranch"),  # ambiguous
    ("Host hazelbranch-*\nHost hazelbranch2-robert\n# Host hazelbranch-x\n", "hazelbranch"),
    ("", "hazelbranch"),
])
def test_target(ssh_config: Path, config: str, expected: str) -> None:
    ssh_config.write_text(config)
    assert _ssh.target("hazelbranch", user="robert") == expected


def test_no_ssh_config_leaves_the_host_to_dns() -> None:
    assert _ssh.target("hazelbranch") == "hazelbranch"


def test_every_ssh_command_uses_the_alias(ssh_config: Path) -> None:
    ssh_config.write_text("Host hazelbranch-robert\n  HostName 192.0.2.1\n")
    assert type_argv(Pane("hazelbranch", "%1"), "hi", "cedar")[-2] == "hazelbranch-robert"
    assert on_host("hazelbranch", "true", "cedar")[-2] == "hazelbranch-robert"
    assert on_host("hazelbranch", "true", "hazelbranch") == ["sh", "-c", "true"]
