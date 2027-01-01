"""Drive the app with Textual's pilot against ccremote's in-memory server."""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from ccremote import Credentials
from ccremote.testing import OAUTH, TRUSTED, FakeServer
from rich.text import Text
from textual.geometry import Offset
from textual.selection import SELECT_ALL, Selection
from textual.widgets import DataTable, Footer, Input, RichLog, Static
from textual.widgets._footer import FooterKey

from agentlanes import ClaudeLane, Entry, PaneLane, Reading
from agentlanes._accounts import Account
from agentlanes._restart import Fleet, Origin
from agentlanes._unattached import View
from ccrtui import RemoteSessions
from ccrtui._app import MessageBox, Prompt, Transcript


@pytest.fixture(autouse=True)
def connected_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """FakeServer sessions start disconnected, which the TUI does not list: a session here
    runs unless its test says `connection_status=…`. FakeServer has no unarchive."""
    add = FakeServer.add_session

    def add_session(self: FakeServer, title: str, **extra: Any) -> str:
        return add(self, title, **{"connection_status": "connected", **extra})

    monkeypatch.setattr(FakeServer, "add_session", add_session)
    session = FakeServer._session

    def with_unarchive(self: FakeServer, req: httpx.Request, sid: str, rest: list[str],
                       *args: Any) -> httpx.Response:
        if rest == ["unarchive"]:
            self.sessions[sid].status = "active"
            return httpx.Response(200, json={})
        return session(self, req, sid, rest, *args)

    monkeypatch.setattr(FakeServer, "_session", with_unarchive)


def make(server: FakeServer) -> RemoteSessions:
    return RemoteSessions(server.client(), lambda: Credentials(OAUTH, TRUSTED), interval=0.2)


def claude(app: RemoteSessions) -> ClaudeLane:
    return next(lane for lane in app.agents.lanes if isinstance(lane, ClaudeLane))


def reach[F: Fleet | None](app: RemoteSessions, fleet: F) -> F:
    """Let the lanes of *app* reach the hosts of *fleet*."""
    app.agents.fleet = fleet
    for lane in app.agents.lanes:
        if isinstance(lane, ClaudeLane | PaneLane):
            lane.fleet = fleet
    return fleet


async def until(pilot: object, cond: Callable[[], bool], timeout: float = 5.0) -> None:
    for _ in range(int(timeout / 0.05)):
        if cond():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not met")


def log_text(app: RemoteSessions) -> str:
    return "\n".join(line.text for line in app.query_one("#log", RichLog).lines)


async def test_list_transcript_send_interrupt_archive(tmp_path: Path) -> None:
    server = FakeServer()
    a = server.add_session("alpha", status_bucket="completed",
                           last_event_at="2026-11-10T10:00:00Z")
    b = server.add_session("beta", status_bucket="blocked", last_event_at="2026-11-11T10:00:00Z",
                           external_metadata={"post_turn_summary": {"needs_action": "Q2.1?"}})
    server.worker_send(b, {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Which branch?"}]}})
    app = make(server)
    reach(app, FakeFleet(tmp_path, {"SIGTERM": '{"ended": [42], "left": []}',
                                         a: "f11e\t/home/m/a\n"}))
    async with app.run_test(size=(120, 40)) as pilot:
        table = app.query_one("#sessions", DataTable)
        await until(pilot, lambda: table.row_count == 2)
        assert [r.id for r in app.rows] == [b, a], "latest end of turn first"
        await until(pilot, lambda: "Which branch?" in log_text(app))

        await pilot.press("m")
        assert isinstance(app.focused, MessageBox)
        await pilot.press(*"main", "enter")
        await until(pilot, lambda: any(e["payload"].get("message", {}).get("content") == "main"
                                       for e in server.sessions[b].inbound))
        sent = next(e for e in server.sessions[b].inbound if e["event_type"] == "user")
        assert sent["payload"]["client_platform"] == "web_claude_ai", "else CC sees a peer"
        await until(pilot, lambda: "📱 you main" in log_text(app))

        server.worker_send(b, {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "git switch main"}}]}})
        await until(pilot, lambda: "🔧 Bash git switch main" in log_text(app))

        await pilot.press("escape", "i")
        await until(pilot, lambda: any(e["payload"].get("request") == {"subtype": "interrupt"}
                                       for e in server.sessions[b].inbound))

        await pilot.press("down")
        await until(pilot, lambda: app.current == a)
        assert "Which branch?" not in log_text(app)

        await pilot.press("x")
        await until(pilot, lambda: server.sessions[a].status == "archived")
        await until(pilot, lambda: [r.id for r in app.rows] == [b])
        assert any("archived: ended pid 42 on ash" in str(n.message)
                   for n in app._notifications)


@pytest.mark.parametrize("found", [
    None,  # no access to the hosts
    {},  # connected, yet its transcript is nowhere
    {"SIGTERM": '{"ended": [], "left": [42]}'}])
async def test_a_session_whose_process_may_still_run_is_not_archived(
        tmp_path: Path, found: dict[str, str] | None) -> None:
    server = FakeServer()
    s = server.add_session("emotions")
    app = make(server)
    if found is not None:
        reach(app, FakeFleet(tmp_path, {**found, **({s: "f11e\t/r\n"} if found else {})}))
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == s)
        await pilot.press("x")
        await until(pilot, lambda: any("emotions not archived" in str(n.message)
                                       for n in app._notifications))
        assert server.sessions[s].status != "archived"


async def test_archiving_ends_the_process_first(tmp_path: Path) -> None:
    server = FakeServer()
    s = server.add_session("emotions")
    seen: list[str] = []

    class Watching(FakeFleet):
        def _run(self, argv: list[str]) -> str:
            if "SIGTERM" in argv[-1]:
                seen.append(server.sessions[s].status)
            return super()._run(argv)

    app = make(server)
    reach(app, Watching(tmp_path, {"SIGTERM": '{"ended": [42], "left": []}', s: "f\t/r\n"}))
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == s)
        await pilot.press("x")
        await until(pilot, lambda: server.sessions[s].status == "archived")
    assert seen and "archived" not in seen


async def test_rename_and_archived_view() -> None:
    server = FakeServer()
    s = server.add_session("old name")
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == s)
        await pilot.press("e")
        inp = app.screen.query_one("#answer", Input)
        inp.value = "new name"
        await pilot.press("enter")
        await until(pilot, lambda: server.sessions[s].title == "new name")
        await until(pilot, lambda: bool(app.rows) and app.rows[0].title == "new name")
        await pilot.press("a")
        await until(pilot, lambda: app.show_archived and app.rows == [])


async def test_api_error_is_a_notification_not_a_crash() -> None:
    server = FakeServer()
    server.add_session("s")
    app = RemoteSessions(server.client(), lambda: Credentials(OAUTH), interval=0.2)  # no trusted
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: any("403" in str(n.message) for n in app._notifications))


async def test_late_events_of_a_session_left_behind_are_dropped() -> None:
    server = FakeServer()
    s = server.add_session("s")
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == s)
        await until(pilot, lambda: app.shown is not None)
        shown = app.shown
        app._draw("cse_other", Reading((Entry("assistant", "stale"),), cursor=99))
        assert "stale" not in log_text(app) and app.shown is shown
        app._draw(s, Reading((Entry("assistant", "newer"),), cursor=9))
        app._draw(s, Reading((Entry("assistant", "stale"),), cursor=8))  # overtaken
        assert "newer" in log_text(app) and "stale" not in log_text(app)


async def test_tab_and_shift_tab_jump_between_list_and_input() -> None:
    server = FakeServer()
    server.add_session("s")
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        assert isinstance(app.focused, DataTable)
        await pilot.press("tab")
        assert isinstance(app.focused, MessageBox)
        await pilot.press("tab")
        assert isinstance(app.focused, DataTable)
        await pilot.press("shift+tab")
        assert isinstance(app.focused, MessageBox)
        await pilot.press("shift+tab")
        assert isinstance(app.focused, DataTable)


async def test_page_keys_scroll_the_transcript_from_the_list_and_the_message_box() -> None:
    server = FakeServer()
    s = server.add_session("s", last_event_at="2026-11-11T10:00:00Z")
    server.add_session("older", last_event_at="2026-11-10T10:00:00Z")

    def say(text: str) -> None:
        server.worker_send(s, {"type": "assistant", "message": {"content": [
            {"type": "text", "text": text}]}})

    for i in range(60):
        say(f"line {i}")
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        log = app.query_one("#log", RichLog)
        await until(pilot, lambda: "line 59" in log_text(app))
        await until(pilot, lambda: log.max_scroll_y > 0 and log.is_vertical_scroll_end)
        for widget in (DataTable, MessageBox):
            assert isinstance(app.focused, widget)
            bottom = log.scroll_y
            await pilot.press("pageup")
            await until(pilot, lambda: log.scroll_y < bottom)  # noqa: B023
            await pilot.press("pagedown")
            await until(pilot, lambda: log.is_vertical_scroll_end)
            assert isinstance(app.focused, widget), "the focus stays"
            assert app.current == s, "the list cursor stays"
            await pilot.press("tab")
        await pilot.press("pageup")
        await pilot.pause()
        up = log.scroll_y
        assert up < log.max_scroll_y
        say("arrived meanwhile")
        await until(pilot, lambda: "arrived meanwhile" in log_text(app))
        await pilot.pause()
        assert log.scroll_y == up, "a poll does not pull the reader back to the end"
        await pilot.press("pagedown", "pagedown")
        await until(pilot, lambda: log.is_vertical_scroll_end)
        app.query_one("#outbox", Static).update("a\nb\nc")
        app.query_one("#outbox", Static).display = True  # the transcript shrinks
        await pilot.pause()
        say("followed again")
        await until(pilot, lambda: "followed again" in log_text(app))
        await until(pilot, lambda: log.is_vertical_scroll_end)


async def test_redrawing_a_pane_screen_leaves_the_reader_where_they_scrolled() -> None:
    server = FakeServer()
    s = server.add_session("s")
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == s)
        await asyncio.sleep(0.3)  # the (empty) transcript is loaded
        log = app.query_one("#log", RichLog)

        def show(last: str) -> None:
            app._draw(s, Reading(view=View(
                True, "\n".join([*(f"row {i}" for i in range(90)), last]))))

        show("one")
        await until(pilot, lambda: log.max_scroll_y > 0 and log.is_vertical_scroll_end)
        await pilot.press("pageup")
        await pilot.pause()
        up = log.scroll_y
        assert 0 < up < log.max_scroll_y
        for last in ("two", "three"):
            show(last)
            await pilot.pause()
            await asyncio.sleep(0.2)
            assert last in log_text(app) and log.scroll_y == up
        await pilot.press("pagedown", "pagedown")
        await until(pilot, lambda: log.is_vertical_scroll_end)
        show("four\nfive")
        await until(pilot, lambda: "five" in log_text(app) and log.is_vertical_scroll_end)


async def test_message_box_wraps_grows_and_ctrl_j_breaks_line() -> None:
    server = FakeServer()
    s = server.add_session("s")
    app = make(server)
    async with app.run_test(size=(60, 40)) as pilot:
        await until(pilot, lambda: app.current == s)
        box = app.query_one("#msg", MessageBox)
        one_line = box.outer_size.height
        await pilot.press("tab", *"word ")
        box.insert("word " * 39)  # typing all 200 keys works too, but takes 15 s
        await pilot.pause()
        assert box.outer_size.height >= one_line + 3, "200 chars in 60 columns: 4+ rows"
        await pilot.press("ctrl+j", *"next")
        assert box.text.endswith("\nnext")
        await pilot.press("enter")
        await until(pilot, lambda: any(
            str(e["payload"].get("message", {}).get("content", "")).endswith("word \nnext")
            for e in server.sessions[s].inbound))
        assert box.text == ""
        await pilot.pause()
        assert box.outer_size.height == one_line, "shrinks back once sent"


async def test_ctrl_l_clears_the_message_box_and_ctrl_z_undoes() -> None:
    server = FakeServer()
    s = server.add_session("s")
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == s)
        box = app.query_one("#msg", MessageBox)
        await pilot.press("tab", *"one", "ctrl+j", *"two", "up", "ctrl+l")
        assert box.text == "", "every line, wherever the cursor is"
        await pilot.press("ctrl+z")
        assert box.text == "one\ntwo"


async def test_footer_lists_the_keys_of_the_focused_part_and_f2_toggles_it() -> None:
    server = FakeServer()
    s = server.add_session("s")
    app = make(server)

    def shown() -> set[str]:
        return {k.description for k in app.query(FooterKey)}

    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == s)
        await until(pilot, lambda: {"Hide keys", "Allow/answer", "Deny", "Quit"} <= shown())
        assert "Send" not in shown()
        await pilot.press("tab")
        await until(pilot, lambda: {"Hide keys", "Send", "New line", "Clear"} <= shown())
        assert "Quit" not in shown(), "q types a q there"
        footer = app.query_one(Footer)
        assert footer.outer_size.height == 1
        await pilot.press("f2")
        assert not footer.display
        await pilot.press("f2")
        assert footer.display
        assert app.query_one("#msg", MessageBox).text == ""


async def test_blank_line_between_messages_and_tool_calls_not_results() -> None:
    server = FakeServer()
    s = server.add_session("s")
    for text in ("first", "second"):
        server.worker_send(s, {"type": "assistant", "message": {"content": [
            {"type": "text", "text": text}]}})
    for cmd in ("ls", "pwd"):
        server.worker_send(s, {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": cmd}}]}})
        server.worker_send(s, {"type": "user", "message": {"content": [
            {"type": "tool_result", "content": f"{cmd} out"}]}})
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: "pwd out" in log_text(app))
        lines = [line.text.strip() for line in app.query_one("#log", RichLog).lines]
        assert lines == ["first", "", "second", "", "🔧 Bash ls", "↳ ls out",
                         "", "🔧 Bash pwd", "↳ pwd out"]


async def test_polling_appends_without_clearing_transcript_or_table() -> None:
    server = FakeServer()
    a = server.add_session("a", external_metadata={"turn": {"ended_at": 2000}})
    b = server.add_session("b", external_metadata={"turn": {"ended_at": 1000}})
    server.worker_send(b, {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "old"}]}})
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == a)
        await pilot.press("down")
        await until(pilot, lambda: "old" in log_text(app))
        log, table = app.query_one("#log", RichLog), app.query_one("#sessions", DataTable)
        clears = {"log": 0, "table": 0}
        log_clear, table_clear = log.clear, table.clear

        def count_log() -> RichLog:
            clears["log"] += 1
            return log_clear()

        def count_table(columns: bool = False) -> DataTable[object]:
            clears["table"] += 1
            return table_clear(columns)

        log.clear = count_log  # type: ignore[method-assign]
        table.clear = count_table  # type: ignore[method-assign]
        server.worker_send(b, {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "new"}]}})
        await until(pilot, lambda: "new" in log_text(app))
        await asyncio.sleep(1.0)  # five more polls
        assert app.current == b and log_text(app).count("old") == 1
        assert clears == {"log": 0, "table": 0}

        server.sessions[b].extra["external_metadata"] = {"turn": {"ended_at": 3000}}  # b ends a turn
        await until(pilot, lambda: [r.id for r in app.rows] == [b, a])
        await asyncio.sleep(0.5)
        assert app.current == b and table.cursor_row == 0
        assert clears["log"] == 0 and clears["table"] == 1, "one rebuild for the new order"


def can_use_tool(rid: str, tool: str, inp: dict[str, object]) -> dict[str, object]:
    return {"type": "control_request", "request_id": rid, "request": {
        "subtype": "can_use_tool", "tool_name": tool, "tool_use_id": f"tu-{rid}", "input": inp}}


def answers(server: FakeServer, sid: str) -> dict[str, dict[str, object]]:
    return {e["payload"]["response"]["request_id"]: e["payload"]["response"]["response"]
            for e in server.sessions[sid].inbound if e["event_type"] == "control_response"}


async def test_allow_deny_and_answer_permission_prompts() -> None:
    server = FakeServer()
    s = server.add_session("s", worker_status="requires_action")
    server.worker_send(s, can_use_tool("r1", "Bash", {"command": "make"}))
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        banner = app.query_one("#pending")
        await until(pilot, lambda: "r1" in app.pending)
        assert banner.display and "✋ Bash" in str(banner.render())
        await pilot.press("y")
        await until(pilot, lambda: "r1" in answers(server, s))
        assert answers(server, s)["r1"] == {"behavior": "allow", "toolUseID": "tu-r1",
                                            "tool_name": "Bash",
                                            "updatedInput": {"command": "make"}}
        await until(pilot, lambda: not banner.display)

        server.worker_send(s, can_use_tool("r2", "Bash", {"command": "rm -rf /"}))
        await until(pilot, lambda: "r2" in app.pending)
        await pilot.press("n", *"too risky", "enter")
        await until(pilot, lambda: "r2" in answers(server, s))
        assert answers(server, s)["r2"]["behavior"] == "deny"
        assert answers(server, s)["r2"]["message"] == "too risky"

        q = {"question": "Which?", "options": [{"label": "A"}, {"label": "B"}]}
        server.worker_send(s, can_use_tool("r3", "AskUserQuestion", {"questions": [q]}))
        await until(pilot, lambda: "r3" in app.pending)
        await pilot.press("y", "2", "enter")
        await until(pilot, lambda: "r3" in answers(server, s))
        assert answers(server, s)["r3"]["updatedInput"] == {
            "questions": [q], "answers": {"Which?": "B"}, "annotations": {}}

        server.worker_send(s, can_use_tool("r4", "Bash", {"command": "ls"}))
        await until(pilot, lambda: "r4" in app.pending)
        server.worker_send(s, {"type": "control_cancel_request", "request_id": "r4"})
        await until(pilot, lambda: not app.pending and not banner.display)


async def test_polling_while_a_dialog_is_open_does_not_crash() -> None:
    server = FakeServer()
    s = server.add_session("s")
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == s)
        await pilot.press("e")
        server.worker_send(s, {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "while dialog open"}]}})
        await asyncio.sleep(1.0)  # five polls behind the dialog
        await pilot.press("escape")
        await until(pilot, lambda: "while dialog open" in log_text(app))


async def test_session_list_and_transcript_side_by_side() -> None:
    server = FakeServer()
    server.add_session("alpha")
    app = make(server)
    async with app.run_test(size=(120, 40)):
        table, log = app.query_one("#sessions").region, app.query_one("#log").region
        msg = app.query_one("#msg").region
        assert table.right <= log.x  # list on the left, transcript on the right
        assert table.height > 30 and log.height > 20  # both span most of the height
        assert msg.x >= log.x and msg.y >= log.bottom  # message box under the transcript


async def test_session_columns_age_and_idle_no_status() -> None:
    server = FakeServer()
    server.add_session("alpha", created_at="2020-01-01T00:00:00Z",
                       last_event_at="2020-01-02T00:00:00Z",
                       external_metadata={"post_turn_summary": {"needs_action": "Q9.9?"},
                                          "context_usage": {"used_tokens": 1, "max_tokens": 4}})
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        table = app.query_one("#sessions", DataTable)
        await until(pilot, lambda: table.row_count == 1 and app.current is not None)
        assert [str(c.label) for c in table.columns.values()] == [
            "", "title\ntype · where", "idle\nage"]
        _, what, when = (str(c) for c in table.get_row_at(0))
        assert what == "alpha\nclaude", "one account: no account label"
        idle, created = when.split("\n")
        assert idle.endswith("d") and created.endswith("d")
        assert int(created[:-1]) == int(idle[:-1]) + 1  # created a day before last event
        info = str(app.query_one("#info", Static).render())
        assert "ctx" not in info and "Q9.9?" in info, "context size: under the message box"
        assert "ctx 1/4 (25%)" in str(app.query_one("#meter", Static).render())


async def test_a_session_takes_two_lines_and_leaves_the_width_to_the_transcript() -> None:
    from agentlanes._tmux import Pane
    server = FakeServer()
    s = server.add_session("t" * 60, created_at="2020-01-01T00:00:00Z")
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == s)
        claude(app).panes = {s: Pane("a-host-with-quite-a-long-name-of-its-own", "%1")}
        table = app.query_one("#sessions", DataTable)
        await until(pilot, lambda: "a-host" in str(table.get_row_at(0)[1]))
        await pilot.pause()
        lines = ["".join(seg.text for seg in strip)[:table.region.width]
                 for strip in app.screen._compositor.render_strips()]
        row = next(i for i, line in enumerate(lines) if "tttt" in line)
        assert "claude · a-host" in lines[row + 1] and "a-host" not in lines[row]
        assert table.region.width <= 54, "the longest title and host"


async def test_select_transcript_with_mouse_and_copy() -> None:
    server = FakeServer()
    s = server.add_session("s")
    server.worker_send(s, {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "copy me please"}]}})
    app = make(server)
    copied: list[str] = []

    def desktop(text: str) -> bool:
        copied.append(text)
        return True
    app.desktop_clipboard = desktop
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: "copy me please" in log_text(app))
        log = app.query_one("#log", RichLog)
        row = next(i for i, line in enumerate(log.lines) if "copy me" in line.text)
        await pilot.mouse_down(log, offset=(1, row))
        await pilot.hover(log, offset=(30, row))
        await pilot.mouse_up(log, offset=(30, row))
        await pilot.pause()
        assert "copy me please" in (app.screen.get_selected_text() or "")
        await pilot.press("ctrl+c")
        await pilot.pause()
        assert not copied and not app.clipboard, "Ctrl+C does not copy"
        await pilot.press("ctrl+g")
        await pilot.pause()
        assert "copy me please" in app.clipboard  # sent as OSC 52
        assert any("copy me please" in t for t in copied), "and to the desktop clipboard"
        assert any("📋 copied" in str(n.message) for n in app._notifications)


async def test_ctrl_g_copies_from_the_message_box_and_the_dialogs() -> None:
    server = FakeServer()
    server.add_session("s")
    app = make(server)
    copied: list[str] = []

    def desktop(text: str) -> bool:
        copied.append(text)
        return True
    app.desktop_clipboard = desktop
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.press("ctrl+g")
        await pilot.pause()
        assert not copied, "nothing selected, nothing copied"

        box = app.query_one("#msg", MessageBox)
        box.focus()
        box.text = "my draft"
        box.select_all()
        await pilot.pause()
        await pilot.press("ctrl+c")
        await pilot.pause()
        assert not copied
        await pilot.press("ctrl+g")
        await pilot.pause()
        assert copied == ["my draft"] and box.text == "my draft"

        app.push_screen(Prompt("Title?", "old title"))
        await pilot.pause()
        app.screen.query_one("#answer", Input).select_all()
        await pilot.press("ctrl+c")
        await pilot.pause()
        assert copied == ["my draft"]
        await pilot.press("ctrl+g")
        await pilot.pause()
        assert copied == ["my draft", "old title"]


async def test_copy_drops_the_line_breaks_that_wrapping_inserted() -> None:
    """A shell command wider than the pane is pasted as the one line it was, whatever
    block it is in; the line breaks of the message itself stay."""
    command = "cd /tmp/some/dir  && sudo install -D -m 644 " + " ".join(
        f"/etc/systemd/system/unit{i}.service" for i in range(6)) + " && echo " + "x" * 150
    server = FakeServer()
    s = server.add_session("s")
    server.worker_send(s, {"type": "assistant", "message": {"content": [{"type": "text", "text": (
        f"- item\n\n  ```sh\n  {command}\n  echo second\n  ```\n\n"
        "| a | b |\n|---|---|\n| " + "cell " * 40 + "| two |\n\n"
        f"- {command.replace('  ', ' ')}\n- last item\n")}]}})
    app = make(server)
    async with app.run_test(size=(120, 60)) as pilot:
        await until(pilot, lambda: "last item" in log_text(app))
        log = app.query_one("#log", Transcript)
        rows = [line.text for line in log.lines]
        assert not any(command in row for row in rows), "the command is wrapped on screen"

        copied = log.get_selection(SELECT_ALL)
        assert copied is not None
        lines = [line.strip() for line in copied[0].split("\n")]
        assert lines[lines.index(command) + 1] == "echo second"
        assert "• " + command.replace("  ", " ") in lines, "also after a table"
        assert "• last item" in lines

        first = next(i for i, row in enumerate(rows) if "cd /tmp" in row)
        x = rows[first].index("sudo")
        part = log.get_selection(Selection(Offset(x, first), Offset(9, first + 1)))
        assert part is not None
        assert "\n" not in part[0] and part[0] in command and part[0].startswith("sudo")


async def test_partial_selection_inside_a_line() -> None:
    server = FakeServer()
    s = server.add_session("s")
    server.worker_send(s, {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "alpha beta gamma"}]}})
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: "alpha beta gamma" in log_text(app))
        log = app.query_one("#log", RichLog)
        row = next(i for i, line in enumerate(log.lines) if "alpha" in line.text)
        x = log.lines[row].text.index("beta") + 1  # +1: the transcript's left padding
        await pilot.mouse_down(log, offset=(x, row))
        await pilot.hover(log, offset=(x + 3, row))
        await pilot.mouse_up(log, offset=(x + 3, row))
        await pilot.pause()
        assert app.screen.get_selected_text() == "beta"


async def test_selection_over_a_prompt_line_wider_than_the_view_renders() -> None:
    """The ⌨️ prefix has a variation selector: Strip.divide then returns two strips,
    not three, when cut right after ⌨ and at the strip's end. A line wider than the
    strip drawn (written before the pane narrowed), selected from its second cell to
    its end, crashed the app."""
    server = FakeServer()
    s = server.add_session("s")
    server.worker_send(s, {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "before"}]}})
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: "before" in log_text(app))
        log = app.query_one("#log", RichLog)
        log.write(Text("⌨️  " + "x" * 150), width=200)
        log.write(Text("after"))
        await pilot.pause()
        row = next(i for i, line in enumerate(log.lines) if "⌨" in line.text)
        await pilot.mouse_down(log, offset=(2, row))  # cell 1 of the line: inside ⌨️
        await pilot.hover(log, offset=(3, row + 1))
        await pilot.mouse_up(log, offset=(3, row + 1))
        await pilot.pause()
        assert "xxx" in (app.screen.get_selected_text() or "")


async def test_poll_landing_right_after_a_cursor_move_keeps_it() -> None:
    server = FakeServer()
    a = server.add_session("a", status_bucket="blocked")
    b = server.add_session("b", status_bucket="completed")
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == a and len(app.rows) == 2)
        table = app.query_one("#sessions", DataTable)
        table.action_cursor_down()  # RowHighlighted(b) is queued, not handled yet
        app._show_rows()  # a poll lands in between
        await until(pilot, lambda: app.current == b)
        assert table.cursor_row == 1


async def test_review_ready_session_asking_a_question_shows_as_blocked() -> None:
    server = FakeServer()
    def say(sid: str, text: str, at: str) -> None:
        server.worker_send(sid, {"type": "assistant", "message": {"content": [
            {"type": "text", "text": text}]}})
        server.sessions[sid].extra["last_event_at"] = at
    a = server.add_session("a", status_bucket="review_ready")
    b = server.add_session("b", status_bucket="review_ready")
    say(a, "CI running. **Need from you**\n- None", "2026-11-10T00:00:00Z")
    say(b, "Wake set.\n\n**Need from you**\n- Q7.1: merge?", "2026-11-01T00:00:00Z")
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: [(r.id, r.state) for r in app.rows] == [(b, "❓"), (a, "⏳")])
        say(a, "Q8.1 in the text but no new event time", "2026-11-10T00:00:00Z")
        await asyncio.sleep(0.6)  # three polls: a's last message is not read again
        assert [r.state for r in app.rows] == ["❓", "⏳"]
        say(a, "**Need from you**\n- Q8.1: go?", "2026-11-11T00:00:00Z")
        await until(pilot, lambda: [r.state for r in app.rows] == ["❓", "❓"])


async def test_done_session_asking_a_question_behind_many_init_events_shows_as_blocked() -> None:
    server = FakeServer()
    def say(sid: str, text: str) -> None:
        server.worker_send(sid, {"type": "assistant", "message": {"content": [
            {"type": "text", "text": text}]}})
    a = server.add_session("a", status_bucket="completed", last_event_at="2026-11-02T00:00:00Z")
    b = server.add_session("b", status_bucket="completed", last_event_at="2026-11-01T00:00:00Z",
                           status_line="Q2.1 settled")
    say(a, "Keys are live.\n\n- Need from you:\n  - Q9.1: rotate?")
    say(b, "Done.\n\n- Need from you: None")
    for _ in range(700):  # an idle session that reconnects sends `init` each time
        server.worker_send(a, {"type": "system", "subtype": "init"})
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: [(r.id, r.state) for r in app.rows] == [(a, "❓"), (b, "✅")])
        server.worker_send(a, {"type": "system", "subtype": "init"})
        server.sessions[a].extra["last_event_at"] = "2026-11-03T00:00:00Z"
        await until(pilot, lambda: claude(app).asks[a].at == "2026-11-03T00:00:00Z")
        assert [r.state for r in app.rows] == ["❓", "✅"]  # one more init: still asking
        say(a, "Rotated.\n\n- Need from you: None")
        server.sessions[a].extra["last_event_at"] = "2026-11-04T00:00:00Z"
        await until(pilot, lambda: [r.state for r in app.rows] == ["✅", "✅"])


async def test_idle_sessions_show_whether_their_context_is_still_cached() -> None:
    server = FakeServer()
    usage = {"cache_read_input_tokens": 9, "cache_creation": {"ephemeral_1h_input_tokens": 1}}
    def add(title: str, **extra: Any) -> str:
        sid = server.add_session(title, last_event_at="2026-10-01T00:00:00Z", external_metadata={
            "context_usage": {"used_tokens": 238405, "max_tokens": 400000}}, **extra)
        server.worker_send(sid, {"type": "assistant", "message": {
            "usage": usage, "content": [{"type": "text", "text": "Done."}]}})  # months ago
        return sid
    cold = add("cold", status_bucket="blocked", worker_status="idle")
    handed = add("handed", status_bucket="completed", worker_status="idle")
    runs = add("runs", status_bucket="working", worker_status="running")
    server.worker_send(handed, {"type": "system", "subtype": "compact_boundary",
                                "compact_metadata": {"post_tokens": 20052}})
    app = make(server)
    async with app.run_test(size=(140, 40)) as pilot:
        table = app.query_one("#sessions", DataTable)
        await until(pilot, lambda: table.row_count == 3)
        idle = {sid: str(table.get_row(sid)[2]).split("\n")[0] for sid in (cold, handed, runs)}
        assert idle[cold].endswith("d🧊") and idle[handed].endswith("d📝")
        assert idle[runs].endswith("d"), "a turn runs: it keeps its cache warm"
        table.move_cursor(row=[r.id for r in app.rows].index(cold))
        await until(pilot, lambda: "🧊 not cached, rewrites 238k" in str(
            app.query_one("#meter", Static).render()))


async def test_opening_a_session_reads_past_pages_of_init_events() -> None:
    server = FakeServer()
    sid = server.add_session("reconnects")
    server.worker_send(sid, {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "the real work"}]}})
    for _ in range(250):  # a worker that reconnects sends `init` each time
        server.worker_send(sid, {"type": "system", "subtype": "init"})
    app = RemoteSessions(server.client(), lambda: Credentials(OAUTH, TRUSTED), interval=0.2,
                         history=100)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: "the real work" in log_text(app))


async def test_messages_go_to_the_tmux_pane_not_the_api() -> None:
    from agentlanes._tmux import Pane
    server = FakeServer()
    s = server.add_session("alpha")
    typed: list[tuple[Pane, str]] = []
    pane = Pane("cedar", "%3")
    app = RemoteSessions(server.client(), lambda: Credentials(OAUTH, TRUSTED), interval=0.2,
                         panes=lambda: {s: pane}, typer=lambda p, t: typed.append((p, t)))
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == s and bool(claude(app).panes))
        await pilot.press("m", *"go on", "enter")
        await until(pilot, lambda: typed == [(pane, "go on")])
        assert not [e for e in server.sessions[s].inbound if e["event_type"] == "user"]


async def test_sent_text_shows_at_once_until_the_transcript_has_it() -> None:
    from agentlanes._tmux import Pane
    server = FakeServer()
    s = server.add_session("alpha")
    typed: list[str] = []
    app = RemoteSessions(server.client(), lambda: Credentials(OAUTH, TRUSTED), interval=60,
                         panes=lambda: {s: Pane("cedar", "%3")},
                         typer=lambda p, t: typed.append(t))
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == s and bool(claude(app).panes))
        await pilot.press("m", *"go on", "enter")
        outbox = app.query_one("#outbox", Static)
        await until(pilot, lambda: outbox.display and "go on" in str(outbox.render()))
        assert "go on" not in log_text(app)
        await until(pilot, lambda: typed == ["go on"])
        server.worker_send(s, {"type": "user", "message": {"content": "go on"}})
        # no 60 s poll: the burst of polls after typing picks the prompt up
        await until(pilot, lambda: "go on" in log_text(app), timeout=4)
        await until(pilot, lambda: not outbox.display)


async def test_slash_command_is_typed_and_leaves_the_outbox_at_once() -> None:
    from agentlanes._tmux import Pane
    server = FakeServer()
    s = server.add_session("alpha")
    typed: list[str] = []
    app = RemoteSessions(server.client(), lambda: Credentials(OAUTH, TRUSTED), interval=60,
                         panes=lambda: {s: Pane("cedar", "%3")},
                         typer=lambda p, t: typed.append(t))
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == s and bool(claude(app).panes))
        await pilot.press("m", *"/cost", "enter")
        await until(pilot, lambda: typed == ["/cost"])
        outbox = app.query_one("#outbox", Static)
        await until(pilot, lambda: not outbox.display)  # /cost never reaches the transcript


async def test_closed_dialog_of_a_slash_command_is_shown() -> None:
    from agentlanes._tmux import Pane
    server = FakeServer()
    s = server.add_session("alpha")
    app = RemoteSessions(server.client(), lambda: Credentials(OAUTH, TRUSTED), interval=60,
                         panes=lambda: {s: Pane("cedar", "%3")},
                         typer=lambda p, t: "\n  Cost  $1.23\n\n  esc to close\n")
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == s and bool(claude(app).panes))
        await pilot.press("m", *"/cost", "enter")
        await until(pilot, lambda: any("$1.23" in str(n.message) and "/cost" in n.title
                                       for n in app._notifications))


async def test_slash_command_is_not_sent_over_the_api() -> None:
    server = FakeServer()
    s = server.add_session("alpha")
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == s)
        await pilot.press("m", *"/compact", "enter")
        box = app.query_one("#msg", MessageBox)
        await until(pilot, lambda: box.text == "/compact")
        assert any("slash command" in str(n.message) for n in app._notifications)
        assert not [e for e in server.sessions[s].inbound if e["event_type"] == "user"]


async def test_each_session_keeps_its_own_unsent_draft() -> None:
    server = FakeServer()
    a = server.add_session("a", last_event_at="2026-11-11T10:00:00Z")
    b = server.add_session("b", last_event_at="2026-11-10T10:00:00Z")
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == a and len(app.rows) == 2)
        box = app.query_one("#msg", MessageBox)
        await pilot.press("tab", *"for a", "shift+tab", "down")
        await until(pilot, lambda: app.current == b)
        assert box.text == "", "b's box does not show a's draft"
        await pilot.press("tab", *"for b", "shift+tab", "up")
        await until(pilot, lambda: app.current == a)
        assert box.text == "for a"
        await pilot.press("tab", *"!", "enter")
        await until(pilot, lambda: any("for a!" in str(e["payload"]) for e in
                                       server.sessions[a].inbound))
        await pilot.press("shift+tab", "down")
        await until(pilot, lambda: app.current == b)
        assert box.text == "for b"
        await pilot.press("up")
        await until(pilot, lambda: app.current == a)
        assert box.text == "", "a sent draft is gone"


async def test_session_without_pane_is_not_sent_and_text_comes_back() -> None:
    server = FakeServer()
    s = server.add_session("alpha")
    calls: list[int] = []

    def no_panes() -> dict[str, object]:
        calls.append(1)
        return {}

    app = RemoteSessions(server.client(), lambda: Credentials(OAUTH, TRUSTED), interval=0.2,
                         panes=no_panes,  # type: ignore[arg-type]
                         typer=lambda p, t: (_ for _ in ()).throw(AssertionError("typed")))
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == s and len(calls) == 1)
        await pilot.press("m", *"hello", "enter")
        box = app.query_one("#msg", MessageBox)
        await until(pilot, lambda: box.text == "hello")
        assert len(calls) == 2, "an unknown session triggers a new census before giving up"
        assert any("no tmux pane" in str(n.message) for n in app._notifications)
        assert not [e for e in server.sessions[s].inbound if e["event_type"] == "user"]


@pytest.mark.parametrize("display, drop, read", [
    ("DISPLAY", "WAYLAND_DISPLAY", ["xclip", "-selection", "clipboard", "-o"]),
    ("WAYLAND_DISPLAY", "DISPLAY", ["wl-paste", "-n"]),
])
def test_desktop_clipboard_really_reaches_the_display(
        monkeypatch: pytest.MonkeyPatch, display: str, drop: str, read: list[str]) -> None:
    """Each backend alone, read back with its own tool: a Wayland session also has an X
    DISPLAY, and what wl-copy holds need not reach xclip."""
    import os
    import shutil
    import subprocess

    from ccrtui._app import desktop_clipboard
    if not os.environ.get(display) or not shutil.which(read[0]):
        pytest.skip(f"no {display}")
    monkeypatch.delenv(drop, raising=False)
    saved = subprocess.run(read, check=False, capture_output=True, timeout=5).stdout
    try:
        assert desktop_clipboard("ccrtui clipboard probe ✅")
        got = subprocess.run(read, check=False, capture_output=True, text=True,
                             timeout=5).stdout
        assert got == "ccrtui clipboard probe ✅"
    finally:
        desktop_clipboard(saved.decode(errors="replace"))


def test_desktop_clipboard_without_display_says_so(monkeypatch: object) -> None:
    from ccrtui._app import desktop_clipboard
    monkeypatch.delenv("DISPLAY", raising=False)  # type: ignore[attr-defined]
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)  # type: ignore[attr-defined]
    assert desktop_clipboard("x") is False


class FakeFleet(Fleet):
    """A Fleet whose hosts answer from *found* (cse → `local\\tcwd`) and whose starts are
    recorded; `release` holds a start until set."""

    def __init__(self, tmp: Path, found: dict[str, str]) -> None:
        self.started: list[tuple[Origin, str]] = []
        super().__init__(cards=list, state=tmp / "origins.json", run=self._run,
                         here="ash")
        self.found = found

    def _run(self, argv: list[str]) -> str:
        return next((v for k, v in self.found.items() if k in argv[-1]), "")

    def start(self, cse: str, origin: Origin, title: str, now: datetime | None = None) -> str:
        self.started.append((origin, title))
        return "emotions-1432"


GONE: dict[str, Any] = {"procs": [], "transcript": None}
ALIVE: dict[str, Any] = {"procs": [{"pid": 4242, "alive": True, "status": "idle"}], "net": "ok"}


def hosts(tmp: Path, facts: dict[str, Any], *sids: str) -> FakeFleet:
    """A fleet where *sids* ran on ash, whose probe answers *facts*."""
    return FakeFleet(tmp, {"pane_current_command": json.dumps(facts),
                           **{s: "f11e\t/home/m/emo\n" for s in sids}})


def said(app: RemoteSessions, text: str) -> list[str]:
    return [str(n.message) for n in app._notifications if text in str(n.message)]


async def test_disconnected_sessions_are_archived_and_never_listed(tmp_path: Path) -> None:
    server = FakeServer()
    on = server.add_session("on")
    off = [server.add_session(t, connection_status="disconnected") for t in ("off1", "off2")]
    app = make(server)
    reach(app, hosts(tmp_path, GONE, *off))
    listed: set[str] = set()
    async with app.run_test(size=(120, 40)) as pilot:
        def swept() -> bool:
            listed.update(r.id for r in app.rows)
            return all(server.sessions[s].status == "archived" for s in off)
        await until(pilot, swept)
        await until(pilot, lambda: len(said(app, "archived, disconnected")) == 2)
        await asyncio.sleep(0.5)
        assert swept() and listed == {on} and server.sessions[on].status != "archived"


@pytest.mark.parametrize("why", ["alive", "host down", "no transcript found", "no hosts"])
async def test_a_disconnected_session_that_may_still_run_is_hidden_not_archived(
        tmp_path: Path, why: str) -> None:
    server = FakeServer()
    on = server.add_session("on")
    s = server.add_session("emotions", connection_status="disconnected")

    class Down(FakeFleet):
        def _run(self, argv: list[str]) -> str:
            if "pane_current_command" in argv[-1]:
                raise subprocess.CalledProcessError(255, argv, "", "No route to host")
            return super()._run(argv)

    app = make(server)
    reach(app, {"alive": hosts(tmp_path, ALIVE, s), "no transcript found":
                     hosts(tmp_path, GONE), "host down": Down(tmp_path, {s: "f11e\t/r\n"}),
                     "no hosts": None}[why])
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: s in app.diagnoses if app.agents.fleet else bool(app.rows))
        await asyncio.sleep(0.6)  # a few polls
        assert [r.id for r in app.rows] == [on] and server.sessions[s].status != "archived"
        assert len(said(app, "emotions not archived: 🟡")) == (why == "alive"), "said once"


async def test_a_session_that_reconnects_meanwhile_is_not_archived(tmp_path: Path) -> None:
    server = FakeServer()
    s = server.add_session("emotions", connection_status="disconnected")

    class Slow(FakeFleet):
        def _run(self, argv: list[str]) -> str:
            server.sessions[s].extra["connection_status"] = "connected"
            return super()._run(argv)

    app = make(server)
    reach(app, Slow(tmp_path, hosts(tmp_path, GONE, s).found))
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: [r.id for r in app.rows] == [s])
        await asyncio.sleep(0.5)
        assert server.sessions[s].status != "archived"


async def test_the_session_being_typed_to_stays_until_the_box_is_left(tmp_path: Path) -> None:
    server = FakeServer()
    s = server.add_session("emotions", last_event_at="2026-12-07T10:00:00Z")
    other = server.add_session("other", last_event_at="2026-12-07T09:00:00Z")
    app = make(server)
    reach(app, hosts(tmp_path, GONE, s))
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == s)
        await pilot.press("m", *"he")
        server.sessions[s].extra["connection_status"] = "disconnected"
        await until(pilot, lambda: bool(app.rows) and app.rows[0].stopped)
        await asyncio.sleep(0.5)
        await pilot.press(*"x")
        assert app.current == s and app.query_one("#msg", MessageBox).text == "hex"
        assert server.sessions[s].status != "archived"
        await pilot.press("escape")
        await until(pilot, lambda: server.sessions[s].status == "archived")
        await until(pilot, lambda: app.current == other)
        assert app.query_one("#msg", MessageBox).text == "" and app.drafts[s] == "hex"


async def test_start_restores_an_archived_session_and_leaves_it_time_to_connect(
        tmp_path: Path) -> None:
    server = FakeServer()
    s = server.add_session("emotions", connection_status="disconnected")
    server.sessions[s].status = "archived"
    app = make(server)
    fleet = reach(app, hosts(tmp_path, GONE, s))
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.press("a")
        await until(pilot, lambda: app.current == s)
        await pilot.press("s")
        await until(pilot, lambda: bool(said(app, "tmux session emotions-1432")))
        assert fleet.started == [(Origin("ash", "/home/m/emo", "f11e"), "emotions")]
        await asyncio.sleep(0.6)  # not connected yet: polls leave it alone
        assert server.sessions[s].status == "active"
        server.sessions[s].extra["connection_status"] = "connected"
        await pilot.press("a")
        await until(pilot, lambda: [r.id for r in app.rows] == [s])


async def test_an_archived_session_still_running_is_not_started(tmp_path: Path) -> None:
    server = FakeServer()
    s = server.add_session("emotions", connection_status="disconnected")
    server.sessions[s].status = "archived"
    app = make(server)
    fleet = reach(app, hosts(tmp_path, ALIVE, s))
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.press("a")
        await until(pilot, lambda: app.current == s)
        await pilot.press("s")
        await until(pilot, lambda: bool(said(app, "not started: 🟡 alive")))
        assert fleet.started == [] and server.sessions[s].status == "archived"


async def test_start_key_says_so_when_no_host_has_the_transcript(tmp_path: Path) -> None:
    server = FakeServer()
    s = server.add_session("gone", connection_status="disconnected")
    server.sessions[s].status = "archived"
    app = make(server)
    fleet = reach(app, FakeFleet(tmp_path, {}))
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.press("a")
        await until(pilot, lambda: app.current == s)
        await pilot.press("s")
        await until(pilot, lambda: bool(said(app, "no transcript bound to")))
        assert fleet.started == [] and server.sessions[s].status == "archived"


async def test_archived_session_keeps_its_transcript() -> None:
    server = FakeServer()
    s = server.add_session("old", connection_status="disconnected")
    server.worker_send(s, {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "archived words"}]}})
    server.sessions[s].status = "archived"
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.press("a")
        await until(pilot, lambda: "archived words" in log_text(app))


async def test_session_list_is_as_wide_as_its_columns_and_grows_with_a_title() -> None:
    server = FakeServer()
    s = server.add_session("short")
    app = make(server)
    async with app.run_test(size=(160, 30)) as pilot:
        table = app.query_one("#sessions", DataTable)
        await until(pilot, lambda: table.row_count == 1)
        await pilot.pause()

        def gap() -> int:
            return table.size.width - sum(c.get_render_width(table) for c in table.columns.values())

        assert 0 <= gap() <= 2, "no blank between the idle column and the session pane"
        server.sessions[s].title = "a title that grew on a later poll"
        await until(pilot, lambda: "grew" in str(table.get_row_at(0)[1]))
        await pilot.pause()
        title = list(table.columns.values())[1]
        assert title.content_width >= len("a title that grew on a later poll"), "not clipped"
        assert 0 <= gap() <= 2 and table.max_scroll_x == 0


def two_accounts(a: FakeServer, b: FakeServer) -> tuple[httpx.Client, list[Account]]:
    """One client in front of two servers, one per account: the bearer token `A:…` or
    `B:…` picks the server, which then sees its usual token."""
    def handle(req: httpx.Request) -> httpx.Response:
        who, _, token = req.headers["authorization"].removeprefix("Bearer ").partition(":")
        if who not in ("A", "B"):
            return httpx.Response(401, json={"error": {"type": "authentication_error"}})
        req.headers["authorization"] = f"Bearer {token}"
        return (a if who == "A" else b).handle(req)

    accounts = [Account("uuid-a", "alice", "ash", "/h/.claude",
                        lambda: Credentials(f"A:{OAUTH}", TRUSTED)),
                Account("uuid-b", "hazelbra", "willow", "/h/.claude",
                        lambda: Credentials(f"B:{OAUTH}", TRUSTED))]
    return httpx.Client(transport=httpx.MockTransport(handle), timeout=5), accounts


async def test_every_account_is_listed_and_driven_with_its_own_credentials() -> None:
    a, b = FakeServer(), FakeServer()
    alpha = a.add_session("alpha", last_event_at="2026-12-07T10:00:00Z")
    beta = b.add_session("beta", last_event_at="2026-12-07T11:00:00Z")
    b.worker_send(beta, {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "from willow"}]}})
    http, accounts = two_accounts(a, b)
    broken = Account("uuid-c", "broken", "oak", "/h/.claude",
                     lambda: Credentials("C:x", TRUSTED))
    app = RemoteSessions(http, lambda: Credentials("nobody", None), interval=0.2,
                         accounts=lambda _: [*accounts, broken])
    told: list[str] = []  # every popup: they expire after 5 s
    notify = app.notify

    def record(message: str, **how: Any) -> None:
        told.append(message)
        notify(message, **how)
    app.notify = record  # type: ignore[method-assign]
    async with app.run_test(size=(140, 40)) as pilot:
        table = app.query_one("#sessions", DataTable)
        await until(pilot, lambda: table.row_count == 2)
        assert {str(table.get_row_at(i)[1]) for i in range(2)} == {
            "alpha\nclaude · alice", "beta\nclaude · hazelbra"}
        await until(pilot, lambda: app.current == beta and "from willow" in log_text(app))
        assert "hazelbra on willow:/h/.claude" in str(app.query_one("#info", Static).render())

        await pilot.press("m", *"hi", "enter")
        await until(pilot, lambda: any(e["event_type"] == "user" for e in b.sessions[beta].inbound))
        await pilot.press("escape", "down", "i")
        await until(pilot, lambda: any(e["payload"].get("request") == {"subtype": "interrupt"}
                                       for e in a.sessions[alpha].inbound))
        await asyncio.sleep(0.6)  # polls go on: the broken account is said once
        said = [t for t in told if "broken (oak:/h/.claude)" in t]
        assert len(said) == 1 and "401" in said[0]


async def test_the_list_says_account_and_host_the_session_runs_or_last_ran_on(
        tmp_path: Path) -> None:
    from agentlanes._tmux import Pane
    a, b = FakeServer(), FakeServer()
    a.add_session("alpha", last_event_at="2026-12-07T10:00:00Z")
    beta = b.add_session("beta", last_event_at="2026-12-07T11:00:00Z")
    gamma = b.add_session("gamma", last_event_at="2026-12-07T09:00:00Z")
    http, accounts = two_accounts(a, b)
    fleet = Fleet(cards=list, state=tmp_path / "origins.json", here="ash")
    fleet.origins[gamma] = Origin("cedar", "/w", "s", "")  # stopped: remembered origin
    app = RemoteSessions(http, lambda: Credentials("nobody", None), interval=0.2,
                         panes=lambda: {beta: Pane("hazelbranch", "%1")},
                         restarter=fleet, accounts=lambda _: accounts)
    async with app.run_test(size=(140, 40)) as pilot:
        table = app.query_one("#sessions", DataTable)

        def shown() -> set[str]:
            return {str(table.get_row_at(i)[1]) for i in range(table.row_count)}
        await until(pilot, lambda: shown() == {"alpha\nclaude · alice",
                                               "beta\nclaude · hazelbra@hazelbranch",
                                               "gamma\nclaude · hazelbra@cedar"})


async def test_a_refused_start_names_accounts_by_label_and_is_archived_again(
        tmp_path: Path) -> None:
    a, b = FakeServer(), FakeServer()
    s = a.add_session("emotions", connection_status="disconnected")
    a.sessions[s].status = "archived"
    http, accounts = two_accounts(a, b)

    class Refusing(FakeFleet):
        def start(self, cse: str, origin: Origin, title: str,
                  now: datetime | None = None) -> str:
            assert a.sessions[s].status == "active", "restored first"
            raise subprocess.CalledProcessError(
                4, ["ssh"], "", "~/.claude is logged in as account uuid-b, not uuid-a that "
                                "owns this session\n")

    app = RemoteSessions(http, lambda: Credentials("nobody", None), interval=0.2,
                         accounts=lambda _: accounts,
                         restarter=Refusing(tmp_path, hosts(tmp_path, GONE, s).found))
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.press("a")
        await until(pilot, lambda: app.current == s)
        await pilot.press("s")
        await until(pilot, lambda: bool(said(
            app, "account hazelbra (uuid-b), not alice (uuid-a)")))
        await until(pilot, lambda: a.sessions[s].status == "archived")


def test_thinking_is_marked_and_dim() -> None:
    from rich.text import Text

    from agentlanes._model import Entry
    from ccrtui._app import render_entry
    shown = render_entry(Entry("thinking", "The pins match."))
    assert isinstance(shown, Text) and shown.plain == "💭 The pins match."
    assert all("dim" in str(span.style) for span in shown.spans) and shown.spans


def test_tool_call_and_result_have_different_colors() -> None:
    from agentlanes._model import Entry
    from ccrtui._app import render_entry
    call = render_entry(Entry("tool", "ls", who="Bash"))
    result = render_entry(Entry("result", "file.txt"))
    assert call.spans[0].style != result.spans[0].style  # type: ignore[union-attr]


async def test_footer_under_the_message_box() -> None:
    from agentlanes._tmux import Pane
    server = FakeServer()
    s = server.add_session("s", external_metadata={
        "model": "claude-opus-5-6", "container_cc_version": "2.1.354",
        "context_usage": {"used_tokens": 89000, "max_tokens": 1000000}})
    app = RemoteSessions(server.client(), lambda: Credentials(OAUTH, TRUSTED), interval=0.2,
                         panes=lambda: {s: Pane("cedar", "%3")})
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: str(app.query_one("#meter", Static).render()) == (
            "💻 cedar · 🧠 opus-5-6 · ctx 89k/1M (9%) · 🔌 claude remote control"))
        assert app.query_one("#meter").region.y == app.query_one("#msg").region.bottom
        assert app.query_one("#meter").region.height == 1


async def test_padlock_in_the_list_and_security_level_in_the_line(tmp_path: Path) -> None:
    server = FakeServer()
    facts = {"confined": (True, "nono", "secure"), "open": (False, None, None), "unknown": None}
    ids = {title: server.add_session(title) for title in facts}
    cards = [{"name": t, "supportedInterfaces": [
                  {"url": "claude-remote-control://session_" + ids[t].removeprefix("cse_")}],
              "x-fleet": {"harness": "claude", "host": "h"} | (dict(zip(
                  ("sandbox_activated", "sandbox_type", "sandbox_profile"), f, strict=True)) if f else {})}
             for t, f in facts.items()]
    fleet = Fleet(cards=lambda: cards, state=tmp_path / "origins.json", run=lambda argv: "", here="h")
    app = RemoteSessions(server.client(), lambda: Credentials(OAUTH, TRUSTED), interval=0.2,
                         panes=fleet.census, restarter=fleet)
    async with app.run_test(size=(120, 40)) as pilot:
        table = app.query_one("#sessions", DataTable)

        def padlocks() -> dict[str, bool]:
            return {t: "🔒" in str(table.get_row(sid)[0]) for t, sid in ids.items()
                    if sid in [r.id for r in app.rows]}
        await until(pilot, lambda: padlocks() == {"confined": True, "open": False, "unknown": False})
        for title, end in (("confined", "🔒 secure"), ("open", "🔓 no-sandbox"),
                           ("unknown", "🔌 claude remote control")):
            table.move_cursor(row=table.get_row_index(ids[title]))
            await until(pilot, lambda end=end: str(  # type: ignore[misc]
                app.query_one("#meter", Static).render()).endswith(end))


@pytest.mark.parametrize("gone", ["#msg", "#log", "#info", "#meter"])
async def test_a_highlight_while_the_app_closes_is_dropped(gone: str) -> None:
    """Closing removes the widgets one by one; a row highlight still queued then finds
    some of them gone."""
    server = FakeServer()
    server.add_session("alpha", last_event_at="2026-12-07T10:00:00Z")
    server.add_session("beta", last_event_at="2026-12-07T09:00:00Z")
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        table = app.query_one("#sessions", DataTable)
        await until(pilot, lambda: table.row_count == 2 and app.current is not None)
        await app.query_one(gone).remove()
        table.move_cursor(row=1)
        await pilot.pause()


async def test_text_from_outside_is_shown_as_is_never_as_markup() -> None:
    server = FakeServer()
    title = 'fix [/cost] ["-S", x] [b]'
    s = server.add_session(title)
    app = make(server)
    async with app.run_test(size=(140, 40), notifications=True) as pilot:
        table = app.query_one("#sessions", DataTable)
        await until(pilot, lambda: app.current == s and table.row_count == 1)
        app.notify(title)

        def shown() -> str:
            return "\n".join("".join(seg.text for seg in strip) for strip in
                             app.screen._compositor.render_strips())
        # in the list, the info line and the popup
        await until(pilot, lambda: shown().count(title) == 3)


async def test_what_a_worker_brings_once_the_app_has_closed_is_dropped() -> None:
    """A fetch under way at exit lands when no screen is left."""
    server = FakeServer()
    server.add_session("alpha")
    app = make(server)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current is not None)
    for land in (app._show_rows, app._show_quotas, app._hold_layout):
        await asyncio.to_thread(app._later, land)
