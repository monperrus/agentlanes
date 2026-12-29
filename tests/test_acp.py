"""The ACP lane against a fake Harness Remote daemon that answers in the shapes seen on willow."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from ccremote import Credentials
from ccremote.testing import OAUTH, TRUSTED, FakeServer
from textual.widgets import Static

from agentlanes import AcpLane, NotSent, Permission, Refused, allow, deny
from agentlanes._acp import LEFT_GRACE, RECENT, transcript
from ccrtui._app import MessageBox, RemoteSessions

from .test_lanes import until

NOW = 1_800_000_000.0
SID = "acp-agentknit-s1"


def message(mid: str, role: str, *parts: dict[str, Any], **info: Any) -> dict[str, Any]:
    return {"info": {"id": mid, "role": role, **info}, "parts": list(parts)}


def text(t: str) -> dict[str, Any]:
    return {"type": "text", "text": t}


def session(sid: str, title: str, **more: Any) -> dict[str, Any]:
    return {"id": sid, "title": title, "directory": "/w", "status": "idle",
            "time": {"created": NOW * 1000, "updated": NOW * 1000}, **more}


class FakeDaemon:
    """One agentknit session `pilot`, and Claude Code, whose sessions the test adds."""

    def __init__(self) -> None:
        self.agents = {"agentknit": "available", "claude": "configured"}
        self.sessions = {"agentknit": [session("s1", "pilot")], "claude": []}
        self.messages = [message("m1", "assistant", text("earlier"))]
        self.asked: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str, Any]] = []
        self.down: set[str] = set()  # agents that fail
        self.password = "pässword"
        self.lost = False  # a prompt gets no answer

    def lane(self, password: str | None = None) -> AcpLane:
        return AcpLane("https://willow.example", lambda _: password or self.password,
                       httpx.MockTransport(self.answer), clock=lambda: NOW)

    def busy(self, busy: bool = True) -> None:
        self.sessions["agentknit"][0]["status"] = {"type": "busy" if busy else "idle"}

    def answer(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else None
        self.calls.append((method, path, body))
        expected = httpx.BasicAuth("harness", self.password)
        if request.headers["authorization"] != expected._auth_header:
            return httpx.Response(401)
        if path == "/v1/machine":
            return httpx.Response(200, json={"agents": [
                {"id": a, "state": s, "capabilities": {"sessionRename": a == "claude"}}
                for a, s in self.agents.items()]})
        agent, _, rest = path.removeprefix("/v1/agents/").partition("/")
        if agent in self.down:
            return httpx.Response(400, json={"error": "adapter gone"})
        if rest == "session":
            return httpx.Response(200, json=self.sessions[agent])
        if rest == "session/status":  # always as an object here
            return httpx.Response(200, json={
                s["id"]: s["status"] if isinstance(s["status"], dict) else {"type": s["status"]}
                for s in self.sessions[agent]})
        if rest == "permission":
            return httpx.Response(200, json=self.asked if agent == "claude" else [])
        if rest.startswith("permission/"):
            found, self.asked = bool(self.asked), []
            return httpx.Response(200, json=found)
        if rest.endswith("/message"):
            return httpx.Response(200, json=self.messages[-int(request.url.params["limit"]):])
        if rest.endswith("/prompt_async") and self.lost:
            raise httpx.ReadTimeout("", request=request)
        return httpx.Response(200, json=True)


def listed(lane: AcpLane) -> dict[str, str]:
    lane.refresh_activity()
    return {r.id: r.state for r in lane.rows()}


def test_recent_and_working_sessions_are_listed_not_the_whole_history() -> None:
    daemon = FakeDaemon()
    edge = {"created": 0, "updated": (NOW - RECENT) * 1000}
    old = {"created": 0, "updated": (NOW - RECENT - 1) * 1000}
    daemon.sessions["claude"] = [
        session("edge", "edge", time=edge), session("old", "old", time=old),
        session("at-work", "w", time=old, status={"type": "busy"}),
        session("asks", "a", time=old), session("other", "o", external=True)]
    daemon.asked = [{"id": "acp-1", "sessionID": "asks", "permission": "ls", "metadata": {}}]
    lane = daemon.lane()
    assert listed(lane) == {SID: "✅", "acp-claude-edge": "✅", "acp-claude-at-work": "⚙️",
                            "acp-claude-asks": "❓"}
    row = next(r for r in lane.rows() if r.id == SID)
    assert (row.harness, row.host, row.title) == ("agentknit", "willow", "pilot")


def test_a_look_starts_no_agent_but_the_two_used_here() -> None:
    daemon = FakeDaemon()
    daemon.agents |= {"codex": "configured", "deepseek": "unavailable"}
    daemon.lane().refresh_activity()
    assert {p.split("/")[3] for _, p, _ in daemon.calls if "/agents/" in p} == {
        "agentknit", "claude"}


@pytest.mark.parametrize(("url", "shown"), [
    ("claude-remote-control://session_x", False), ("tmux://willow/s?pane=%2594", False),
    ("claude-sendmessage://willow/robert/x", True)])
def test_a_session_that_another_lane_serves_is_left_to_it(url: str, shown: bool) -> None:
    daemon = FakeDaemon()
    daemon.sessions["claude"] = [session("u1", "both")]
    lane = daemon.lane()
    lane.refresh_activity()
    lane.feed([{"supportedInterfaces": [{"url": url}], "x-fleet": {"read": [
        {"means": "claude-transcript", "address": "/h/.claude/projects/-w/u1.jsonl"}]}}])
    assert lane.has("acp-claude-u1") is shown
    if not shown:
        with pytest.raises(NotSent, match="another lane"):
            lane.send("acp-claude-u1", "x")
        assert not [p for _, p, _ in daemon.calls if p.endswith("prompt_async")]


def test_a_message_waits_for_a_census_that_says_who_runs_the_session() -> None:
    lane = FakeDaemon().lane()
    assert lane.needs_census(SID)
    lane.feed([], confirmed=False)
    assert lane.needs_census(SID), "remembered from an earlier start"
    lane.feed([])
    assert not lane.needs_census(SID)


def test_a_transcript_has_calls_results_and_the_ends_of_turns() -> None:
    call = {"type": "tool", "tool": "Bash", "state": {
        "status": "completed", "input": {"command": "ls"}, "output": "a\nb"}}
    failed = {"type": "tool", "tool": "read_file", "state": {
        "status": "error", "title": "read_file x", "error": "gone"}}
    messages = [message("1", "user", text("go")),
                message("2", "assistant", {"type": "reasoning", "text": "hm"}, call, failed),
                message("3", "assistant", text("done")), message("4", "user", text("more")),
                message("5", "assistant", error={"message": "quota"})]
    got = [(e.kind, e.text) for e in transcript(messages, busy=True)]
    assert got == [("you", "go"), ("thinking", "hm"), ("tool", "ls"), ("result", "a\nb"),
                   ("tool", "read_file x"), ("error", "gone"), ("assistant", "done"),
                   ("turn", ""), ("you", "more"), ("error", "quota")]
    assert transcript(messages, busy=False)[-1].kind == "turn"
    assert transcript([], busy=False) == ()


def test_a_reading_keeps_what_the_last_page_no_longer_has() -> None:
    daemon = FakeDaemon()
    daemon.messages = [message(str(n), "assistant", text(str(n))) for n in range(50)]
    lane = daemon.lane()
    lane.refresh_activity()
    first = lane.read(SID)
    assert lane.read(SID, first) is first
    daemon.messages += [message("50", "user", text("50")), message("51", "assistant", text("51"))]
    second = lane.read(SID, first)
    assert second.entries[:len(first.entries)] == first.entries, "appended to, not redrawn"
    assert [e.text for e in second.entries if e.kind != "turn"] == [str(n) for n in range(52)]
    daemon.messages = [message("new", "assistant", text("other ids"))]  # loaded again
    assert [e.text for e in lane.read(SID, second).entries] == ["other ids", ""]


def test_a_turn_that_ended_with_a_question_needs_you() -> None:
    daemon = FakeDaemon()
    daemon.busy()
    lane = daemon.lane()
    assert listed(lane) == {SID: "⚙️"}
    daemon.busy(False)
    daemon.messages = [message("m2", "assistant", text("Need from you:\n- Q1.1 which one?"))]
    assert listed(lane) == {SID: "❓"}
    lane.send(SID, "the first")
    assert [r.state for r in lane.rows()] == ["⚙️"]


@pytest.mark.parametrize(("yes", "reply"), [(True, "once"), (False, "reject")])
def test_a_prompt_is_shown_and_answered(yes: bool, reply: str) -> None:
    daemon = FakeDaemon()
    daemon.sessions["claude"] = [session("c1", "c")]
    daemon.asked = [{"id": "acp-1", "sessionID": "c1", "permission": "rm x",
                     "metadata": {"toolName": "Bash", "command": "rm x"}}]
    lane = daemon.lane()
    lane.refresh_activity()
    (perm,) = lane.read("acp-claude-c1").pending.values()
    assert isinstance(perm, Permission) and (perm.tool_name, perm.describe()) == ("Bash", "rm x")
    lane.answer("acp-claude-c1", perm, allow(perm) if yes else deny(perm, ""))
    assert daemon.calls[-1] == ("POST", "/v1/agents/claude/permission/acp-1/reply",
                                {"reply": reply})
    with pytest.raises(OSError, match="no longer open"):
        lane.answer("acp-claude-c1", perm, allow(perm))


def test_interrupt_and_rename() -> None:
    daemon = FakeDaemon()
    daemon.sessions["claude"] = [session("c1", "c")]
    lane = daemon.lane()
    lane.refresh_activity()
    lane.interrupt(SID)
    assert daemon.calls[-1][:2] == ("POST", "/v1/agents/agentknit/session/s1/abort")
    lane.rename("acp-claude-c1", "better")
    assert daemon.calls[-1] == ("PATCH", "/v1/agents/claude/session/c1", {"title": "better"})
    assert "better" in [r.title for r in lane.rows()]
    with pytest.raises(Refused, match="cannot be renamed"):
        lane.rename(SID, "x")


def test_a_failure_is_said_once_and_what_was_known_stays() -> None:
    daemon = FakeDaemon()
    daemon.sessions["claude"] = [session("c1", "c")]
    lane = daemon.lane()
    lane.refresh_activity()
    daemon.down = {"claude"}
    assert listed(lane) == {SID: "✅", "acp-claude-c1": "✅"}
    assert lane.refresh() == ["claude on willow: HTTP 400: adapter gone"]
    lane.refresh_activity()
    assert lane.refresh() == []


def test_a_missing_or_wrong_password_says_what_to_do_and_is_not_shown() -> None:
    def none(_: str) -> str:
        raise LookupError("no password: run `remote-agent login`")
    daemon = FakeDaemon()
    for lane in (AcpLane("https://t.example", none), daemon.lane("wrong")):
        assert not lane.refresh_activity()
        (said,) = lane.refresh()
        assert "remote-agent login" in said and "wrong" not in said


def test_a_message_without_an_answer_may_have_been_sent() -> None:
    daemon = FakeDaemon()
    lane = daemon.lane()
    lane.refresh_activity()
    daemon.lost = True
    with pytest.raises(NotSent) as err:
        lane.send(SID, "x")
    assert err.value.maybe


@pytest.mark.parametrize("command", ["/exit", "/quit"])
@pytest.mark.parametrize("busy", [True, False])
def test_exit_leaves_the_session_and_is_no_prompt(command: str, busy: bool) -> None:
    daemon = FakeDaemon()
    lane = daemon.lane()
    lane.refresh_activity()
    daemon.busy(busy)  # since the last look
    sent = lane.send(SID, command)
    assert sent.left and not sent.echoed
    assert not lane.has(SID) and lane.rows() == []
    done = [(m, p.rpartition("/")[2]) for m, p, _ in daemon.calls if m != "GET"]
    assert done == ([("POST", "abort")] if busy else []), "nothing is prompted or deleted"
    assert listed(lane) == {}, "the turn may still be ending"


def test_a_session_left_is_listed_again_once_used_or_still_at_work() -> None:
    daemon = FakeDaemon()
    lane = daemon.lane()
    lane.refresh_activity()
    lane.send(SID, "/exit")
    used = daemon.sessions["agentknit"][0]["time"]
    used["updated"] = (NOW + LEFT_GRACE) * 1000
    assert listed(lane) == {}
    used["updated"] += 1000
    assert listed(lane) == {SID: "✅"}
    used["updated"] = NOW * 1000
    daemon.busy()
    lane.clock = lambda: NOW + LEFT_GRACE + 1
    assert listed(lane) == {SID: "⚙️"}


def test_a_session_left_stays_so_at_the_next_start(tmp_path: Path) -> None:
    daemon, state = FakeDaemon(), tmp_path / "new" / "left.json"

    def lane() -> AcpLane:
        return AcpLane("https://t.example", lambda _: daemon.password,
                       httpx.MockTransport(daemon.answer), clock=lambda: NOW, state=state)
    first = lane()
    first.refresh_activity()
    first.send(SID, "/exit")
    assert listed(lane()) == {}
    state.write_text("[broken")
    assert listed(lane()) == {SID: "✅"}


def test_an_exit_that_fails_leaves_the_session_listed() -> None:
    daemon = FakeDaemon()
    lane = daemon.lane()
    lane.refresh_activity()
    daemon.down = {"agentknit"}
    with pytest.raises(OSError, match="adapter gone"):
        lane.send(SID, "/exit")
    assert lane.has(SID)


async def test_exit_in_the_tui_drops_the_row_and_what_you_type_next_reaches_nobody() -> None:
    daemon = FakeDaemon()
    daemon.sessions["claude"] = [session("c1", "other")]
    app = RemoteSessions(FakeServer().client(), lambda: Credentials(OAUTH, TRUSTED), interval=0.2,
                         lanes=[daemon.lane()])
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: SID in [r.id for r in app.rows])
        await until(pilot, lambda: app.current is not None)
        while app.current != SID:
            await pilot.press("down")
            await pilot.pause()
        await pilot.press("m", *"/exit", "enter")
        await until(pilot, lambda: SID not in [r.id for r in app.rows])
        assert not isinstance(app.focused, MessageBox)
        assert any("left pilot" in n.message for n in app._notifications)
        assert not app.outbox.get(SID)
        assert not [p for _, p, _ in daemon.calls if p.endswith("prompt_async")]


async def test_the_tui_lists_reads_and_sends_over_it() -> None:
    daemon = FakeDaemon()
    app = RemoteSessions(FakeServer().client(), lambda: Credentials(OAUTH, TRUSTED), interval=0.2,
                         lanes=[daemon.lane()])
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: SID in [r.id for r in app.rows])
        await until(pilot, lambda: app.shown is not None and bool(app.shown.entries))
        assert str(app.query_one("#meter", Static).render()) == "💻 willow · 🔌 acp"
        await pilot.press("m", *"hello", "enter")
        await until(pilot, lambda: ("POST", "/v1/agents/agentknit/session/s1/prompt_async", {
            "parts": [{"type": "text", "text": "hello"}]}) in daemon.calls)
