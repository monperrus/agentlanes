"""The machine's own settings: the ACP daemon, and the hosts behind agent-bridge."""

from __future__ import annotations

import json

import pytest

from agentlanes import _bridge, _config, acp_url, lanes


def write(text: str) -> None:
    _config.PATH.write_text(text)


def test_without_a_file_no_daemon_is_asked() -> None:
    assert acp_url() == ""
    assert [lane.kind for lane in lanes(lambda argv: "", "here")] == ["codex", "agentknit"]


def test_the_daemon_is_the_one_of_the_file_unless_one_is_given() -> None:
    write('[acp]\nurl = "https://harness.example.org"\n')
    assert acp_url() == "https://harness.example.org"
    assert [lane.kind for lane in lanes(lambda argv: "", "here")] == ["codex", "agentknit", "acp"]
    assert len(lanes(lambda argv: "", "here", acp="")) == 2


def test_the_bridged_hosts_are_those_of_the_file_else_of_the_fleet() -> None:
    _bridge.FLEET.write_text(json.dumps({"agent_bridge": {"hosts": ["far"], "rendezvous": "here"}}))
    assert _bridge.bridged("far", "here") and not _bridge.bridged("other", "here")
    write('[bridge]\nhosts = ["other", "here"]\n')
    assert _bridge.bridged("other", "here") and not _bridge.bridged("far", "here")
    assert not _bridge.bridged("here", "here"), "a file shared by all hosts may name this one"


@pytest.mark.parametrize("text", ["[acp", "acp = 1", "[acp]\nurl = 1", '[bridge]\nhosts = "far"'])
def test_a_wrong_file_is_said_with_its_path(text: str) -> None:
    write(text)
    with pytest.raises(ValueError, match=r"config\.toml"):
        acp_url()
        _bridge.bridged("far", "here")
