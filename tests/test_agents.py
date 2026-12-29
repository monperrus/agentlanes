"""The library on its own, without the TUI: one list over every lane, and one way to send."""

from __future__ import annotations

from pathlib import Path

import pytest
from ccremote import Credentials
from ccremote.testing import OAUTH, TRUSTED, FakeServer

from agentlanes import Agents, Fleet, NotSent, NotStarted, NotTerminated, lanes

from .test_lanes import AK_CARD, CODEX_CARD, Host


def agents_of(server: FakeServer, tmp_path: Path, host: Host) -> Agents:
    fleet = Fleet(cards=lambda: [CODEX_CARD, AK_CARD], state=tmp_path / "origins.json", run=host,
                  here="ash")
    return Agents(server.client(), lambda: Credentials(OAUTH, TRUSTED), fleet=fleet,
                  panes=fleet.census, lanes=lanes(host, "ash"))


def test_one_list_over_every_lane(tmp_path: Path) -> None:
    server = FakeServer()
    s = server.add_session("alpha", connection_status="connected")
    agents = agents_of(server, tmp_path, Host({}))
    assert not agents.remember(), "no earlier census"
    assert [r.id for r in agents.rows(agents.refresh().live)] == [s]
    agents.census()
    assert len(agents.rows([])) == 0, "not listed until adopted"
    agents.adopt_census()
    listed = agents.rows(agents.refresh().live)
    assert {r.harness: r.title for r in listed} == {
        "claude": "alpha", "codex": "watch", "agentknit": "hud"}
    assert {agents.lane_of(r.id) is None for r in listed if r.harness == "claude"} == {True}
    assert agents_of(server, tmp_path, Host({})).remember(), "the next start remembers it"


def test_what_cannot_be_done_is_raised_not_said(tmp_path: Path) -> None:
    server = FakeServer()
    s = server.add_session("alpha", connection_status="connected")
    agents = agents_of(server, tmp_path, Host({}))
    row = agents.refresh().live[0]
    assert agents.unmapped(s)
    with pytest.raises(NotSent, match="no tmux pane known"):
        agents.send(s, "hello")
    agents.fleet = None
    with pytest.raises(NotTerminated):
        agents.archive(row)
    assert server.sessions[s].status != "archived"
    assert issubclass(NotStarted, Exception)
