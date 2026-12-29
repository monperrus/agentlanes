"""The library on its own, without the TUI: every lane under the same abstraction."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from ccremote import Credentials
from ccremote.testing import OAUTH, TRUSTED, FakeServer

from agentlanes import (
    AgentknitLane,
    Agents,
    CodexLane,
    Fleet,
    Lane,
    NotSent,
    NotTerminated,
    Pane,
    Refused,
    connect,
)

from .test_acp import FakeDaemon
from .test_lanes import AK_CARD, CODEX_CARD, JOURNAL, ROLLOUT, Host, item, rollout

PANE_CARD = {
    "name": "stuck", "supportedInterfaces": [{"url": "tmux://ash/tmp/s?pane=%2594"}],
    "x-fleet": {"harness": "claude", "host": "ash", "pid": 42, "session": "f11e"}}
SCREEN = {"alive": True, "screen": "earlier", "dialog": "", "status": "idle"}
OPERATIONS = {"interrupt", "answer", "press", "rename", "archive", "start", "open", "attach"}


class Hosts(Host):
    """`Host`, and a tmux pane that shows SCREEN."""

    def __call__(self, argv: list[str]) -> str:
        return json.dumps(SCREEN) if "capture-pane" in argv[-1] else super().__call__(argv)


def fleet_of(server: FakeServer, tmp_path: Path) -> tuple[Agents, dict[str, str], list[str]]:
    """Agents over one session per lane: title → id, and what was typed into panes."""
    s = server.add_session("alpha", connection_status="connected")
    server.worker_send(s, {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "earlier"}]}})
    rc = {"name": "alpha", "supportedInterfaces": [
        {"url": "claude-remote-control://session_" + s.removeprefix("cse_")},
        {"url": "tmux://ash/tmp/s?pane=%2595"}], "x-fleet": {"host": "ash"}}
    host = Hosts({
        ROLLOUT: rollout(item({"type": "message", "role": "assistant",
                               "content": [{"type": "output_text", "text": "earlier"}]})),
        JOURNAL: rollout({"type": "message", "msg": {"role": "assistant", "content": "earlier"}})})
    fleet = Fleet(cards=lambda: [rc, PANE_CARD, CODEX_CARD, AK_CARD],
                  state=tmp_path / "origins.json", run=host, here="ash")
    typed: list[str] = []

    def typer(pane: Pane, text: str) -> None:
        typed.append(text)
    agents = connect(server.client(), lambda: Credentials(OAUTH, TRUSTED), fleet=fleet,
                     panes=fleet.census, typer=typer,
                     others=[CodexLane(host, "ash"), AgentknitLane(host, "ash"),
                             FakeDaemon().lane()])
    agents.census()
    agents.refresh_activity()
    assert agents.refresh() == []
    return agents, {r.title: r.id for r in agents.rows()}, typed


@pytest.mark.parametrize("title", ["alpha", "stuck", "watch", "hud", "pilot"])
def test_what_every_lane_does(tmp_path: Path, title: str) -> None:
    """List, read, read again, send, and refuse what is not in `can`: the same calls on each."""
    agents, ids, _ = fleet_of(FakeServer(), tmp_path)
    assert set(ids) == {"alpha", "stuck", "watch", "hud", "pilot"}
    sid = ids[title]
    lane = agents.lane_of(sid)
    assert lane is not None and [x for x in agents.lanes if x.has(sid)] == [lane], "one lane each"
    row = next(r for r in lane.rows() if r.id == sid)
    assert row.harness == ("agentknit" if lane.kind == "acp" else lane.kind) and lane.rows(archived=True) == []
    reading = agents.read(sid)
    shown = (reading.view.screen if reading.view
             else [e.text for e in reading.entries if e.kind != "turn"][-1])
    assert shown == "earlier"
    assert agents.read(sid, reading) == reading, "nothing new"
    agents.send(sid, "hello")
    assert lane.can <= OPERATIONS
    for op in OPERATIONS:
        # one lane, several harnesses: agentknit has no rename, whatever `can` says
        assert bool(agents.refusal(sid, op)) == (
            op not in lane.can or (title, op) == ("pilot", "rename"))
    if agents.refusal(sid, "rename"):
        with pytest.raises(Refused, match="."):
            agents.rename(sid, "x")


def test_each_lane_has_its_own_name(tmp_path: Path) -> None:
    agents, ids, _ = fleet_of(FakeServer(), tmp_path)
    assert {title: agents.lane_name(sid) for title, sid in ids.items()} == {
        "alpha": "claude remote control", "stuck": "claude tmux pane",
        "watch": "codex", "hud": "agentknit", "pilot": "acp"}
    assert agents.lane_name("gone") == ""


def test_a_message_goes_over_the_lane_of_its_session(tmp_path: Path) -> None:
    agents, ids, typed = fleet_of(FakeServer(), tmp_path)
    for title in ("alpha", "stuck"):
        agents.send(ids[title], title)
    assert typed == ["alpha", "stuck"], "both Claude lanes type into the pane"
    agents.send(ids["watch"], "x")
    agents.send(ids["hud"], "x")
    assert typed == ["alpha", "stuck"]


def test_a_reading_goes_on_from_the_one_before(tmp_path: Path) -> None:
    server = FakeServer()
    agents, ids, _ = fleet_of(server, tmp_path)
    first = agents.read(ids["alpha"])
    server.worker_send(ids["alpha"], {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "later"}]}})
    second = agents.read(ids["alpha"], first)
    assert [e.text for e in second.entries] == ["earlier", "later"]
    assert second.entries[:1] == first.entries and second.cursor > first.cursor


def test_what_cannot_be_done_is_raised_not_said() -> None:
    server = FakeServer()
    s = server.add_session("alpha", connection_status="connected")
    agents = connect(server.client(), lambda: Credentials(OAUTH, TRUSTED), panes=dict)
    agents.refresh()
    with pytest.raises(NotSent, match="no tmux pane known"):
        agents.send(s, "hello")
    with pytest.raises(NotSent, match="no longer listed"):
        agents.send("codex-gone", "hello")
    with pytest.raises(NotTerminated):
        agents.archive(agents.rows()[0])
    assert server.sessions[s].status != "archived"


def test_a_lane_that_only_lists_reads_and_sends_needs_nothing_else() -> None:
    lane = Lane()
    lane.kind = "new"
    assert not (lane.refresh() or lane.stopped() or lane.quotas())
    assert not lane.refresh_activity() and not lane.discover() and lane.owner("x") == ""
    for call in (lane.interrupt, lane.restore, lane.url, lane.diagnose, lane.archive_stopped):
        with pytest.raises(Refused, match="^new session: "):
            call("x")
