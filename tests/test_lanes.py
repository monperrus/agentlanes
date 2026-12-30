"""The lanes to Codex and agentknit: what each lists, reads and sends, on canned records."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import socket
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from ccremote import Credentials
from ccremote.testing import OAUTH, TRUSTED, FakeServer
from textual.widgets import RichLog

from agentlanes import NotSent, Sent, _lanes, _tmux, lanes
from agentlanes._lanes import (
    AgentknitLane,
    CodexLane,
    agentknit_entries,
    agentknit_targets,
    codex_entries,
    codex_targets,
    control_request,
)
from agentlanes._model import Entry
from agentlanes._restart import Fleet
from agentlanes._tmux import pane_of
from ccrtui import RemoteSessions
from ccrtui._app import MessageBox
from ccrtui._format import footer

from .test_app import reach

Json = dict[str, Any]
THREAD = "01a00000-0000-7000-8000-000000000001"
SID = "3762aa54ac3d"
ROLLOUT = "/home/m/.codex/sessions/2026/12/27/rollout-2026-12-27T17-00-24-" + THREAD + ".jsonl"
JOURNAL = f"/home/m/.local/share/agent_probe/zai-glm-5-4/{SID}_journal.jsonl"
SOCKET = f"/home/m/.local/share/agent_probe/zai-glm-5-4/{SID}_control.sock"


def card(name: str, harness: str, host: str, *urls: str,
         read: tuple[tuple[str, str], ...] = ()) -> Json:
    return {
        "name": name,
        "supportedInterfaces": [{"url": u, "protocolBinding": u.partition("://")[0]} for u in urls],
        "x-fleet": {"id": f"{harness}:{host}:robert:{name}", "harness": harness, "host": host,
                    "cwd": f"/home/m/{name}", "session": THREAD if harness == "codex" else SID,
                    "started_at": "2026-12-27T17:00:00+0100",
                    "read": [{"means": m, "address": a, "host": host} for m, a in read]},
    }


CODEX_CARD = card("watch", "codex", "ash",
                  "tmux://ash/hud:5.0?pane=%25986&socket=%2Ftmp%2Ftmux-1001%2Fdefault",
                  f"codex-queue://ash/robert/{THREAD}",
                  read=(("codex-rollout", ROLLOUT),))
AK_URL = f"agentknit-control://ash/robert/{SOCKET}"  # as agents.py writes it: the socket's path
AK_CARD = card("hud", "agentknit", "ash", AK_URL,
               read=(("agentknit-journal", JOURNAL),))


class Host:
    """What the hosts answer: a transcript per path, the control socket's reply, what was run."""

    def __init__(self, files: dict[str, str], reply: str = '{"ok": true}\n') -> None:
        self.files, self.reply = files, reply
        self.ran: list[list[str]] = []
        self.times: dict[str, int] = {}  # transcript path → mtime

    def __call__(self, argv: list[str]) -> str:
        self.ran.append(argv)
        script = argv[-1]
        if "socket.socket" in script:  # the control socket request
            return self.reply
        if "stat -c" in script:
            return "".join(f"{at} {f}\n" for f, at in self.times.items() if f in script)
        if "tail -c" not in script:  # a send: nothing to answer
            return ""
        path = next((f for f in self.files if f in script), "")
        if not path:
            raise subprocess.CalledProcessError(1, argv, stderr="tail: cannot open 'x': No such file")
        return self.files[path][-_lanes.TAIL:]


def rollout(*records: Json) -> str:
    return "".join(json.dumps(r) + "\n" for r in records)


def item(payload: Json) -> Json:
    return {"type": "response_item", "payload": payload}


def event(payload: Json) -> Json:
    return {"type": "event_msg", "payload": payload}


def test_codex_entries_reads_a_rollout() -> None:
    text = rollout(
        {"type": "session_meta", "payload": {"id": THREAD, "cwd": "/home/m/watch"}},
        item({"type": "message", "role": "developer",
              "content": [{"type": "input_text", "text": "You are Codex"}]}),
        item({"type": "message", "role": "user",
              "content": [{"type": "input_text", "text": "first kernel patch merged"}]}),
        item({"type": "reasoning", "summary": [], "encrypted_content": "gAAAA"}),
        item({"type": "custom_tool_call", "name": "exec", "input": "await tools.exec_command({})"}),
        item({"type": "custom_tool_call_output", "output": [{"type": "input_text", "text": "ok"}]}),
        item({"type": "message", "role": "assistant",
              "content": [{"type": "output_text", "text": "Documented."}]}),
        event({"type": "task_complete", "last_agent_message": "Documented."}),
    )
    assert [(e.kind, e.text, e.who) for e in codex_entries(text.split("\n"))] == [
        ("you", "first kernel patch merged", ""),
        ("tool", "await tools.exec_command({})", "exec"),
        ("result", "ok", ""),
        ("assistant", "Documented.", ""),
        ("turn", "", ""),
    ]


def test_codex_entries_shows_what_was_typed_not_what_the_harness_said() -> None:
    """Codex writes its instructions into the rollout as messages of the `user` role, marked by
    `content_item_kinds` (`agents_md.instructions`, `environments.environment_context`); what
    the operator typed is `user.text`. An older rollout carries no kinds: its user messages
    are shown. Shown as typed, the instructions read as something you said (seen live,
    2026-12-28)."""
    def user(text: str, kinds: list[str] | None) -> Json:
        p: Json = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}
        if kinds is not None:
            p["internal_chat_message_metadata_passthrough"] = {"content_item_kinds": kinds}
        return item(p)
    lines = [json.dumps(r) for r in (
        user("# AGENTS.md instructions\n<INSTRUCTIONS>", ["agents_md.instructions",
                                                           "environments.environment_context"]),
        user("<environment_context>", ["environments.environment_context"]),
        user("first kernel patch merged", ["user.text"]),
        user("no kinds here: an older rollout", None),
    )]
    assert [(e.kind, e.text) for e in codex_entries(lines)] == [
        ("you", "first kernel patch merged"), ("you", "no kinds here: an older rollout")]


def test_codex_entries_skips_what_it_cannot_read() -> None:
    lines = ["not json", json.dumps({"type": "turn_context"}), json.dumps({"type": "response_item"}),
             json.dumps(item({"type": "message", "role": "user", "content": "a string"}))]
    assert codex_entries(lines) == []


def test_agentknit_entries_reads_a_journal() -> None:
    lines = [json.dumps(r) for r in (
        {"seq": 1, "type": "turn_start", "task": "add the lanes"},
        {"seq": 2, "type": "message", "msg": {"role": "user", "content": [{"type": "text",
                                                                           "text": "add the lanes"}]}},
        {"seq": 3, "type": "tool_start", "call_id": "c1", "name": "exec_shell",
         "args": {"command": "ls"}},
        {"seq": 4, "type": "tool_end", "call_id": "c1", "name": "exec_shell", "result": "a.json"},
        {"seq": 5, "type": "message", "msg": {"role": "assistant", "content": [{"type": "text",
                                                                              "text": "Done."}]}},
        {"seq": 6, "type": "turn_end"},
        {"seq": 7, "type": "reset_messages", "reason": "compaction", "messages": []},
    )]
    assert [(e.kind, e.text, e.who) for e in agentknit_entries(lines)] == [
        ("you", "add the lanes", ""),
        ("tool", "ls", "exec_shell"),
        ("result", "a.json", ""),
        ("assistant", "Done.", ""),
        ("turn", "", ""),
    ]


def test_agentknit_entries_shows_the_task_once() -> None:
    # a turn's task is both `turn_start` and the user `message` that follows, which also
    # carries the harness's own lines: the task is the line shown
    lines = [json.dumps(r) for r in (
        {"type": "turn_start", "task": "hello"},
        {"type": "message", "msg": {"role": "user", "content": [{"type": "text", "text": "hello\n"
                                                                     "<session_time>x</session_time>"}]}},
    )]
    assert [(e.kind, e.text) for e in agentknit_entries(lines)] == [("you", "hello")]


def test_agentknit_entries_reads_a_live_journal() -> None:
    """A record as a live session writes it (`392b25c1f6b2`, 2026-12-28): the message text is
    a plain string, not a list of blocks. The first parser read blocks only, so no real
    session ever showed its replies."""
    lines = [json.dumps(r) for r in (
        {"seq": 1, "ts": "2026-12-28T09:28:14.618+01:00", "type": "turn_start", "task": "say PONG"},
        {"seq": 2, "type": "message", "msg": {"role": "user", "content": "say PONG\n\n<session_time>x"
                                                               "</session_time>"}},
        {"seq": 3, "ts": "2026-12-28T09:28:24.982+01:00", "type": "message",
         "msg": {"role": "assistant", "content": "PONG", "ts": "2026-12-28T09:28:24+01:00"}},
        {"seq": 4, "type": "turn_end"},
    )]
    assert [(e.kind, e.text) for e in agentknit_entries(lines)] == [
        ("you", "say PONG"), ("assistant", "PONG"), ("turn", "")]


def test_agentknit_entries_shows_a_tool_calling_message_once() -> None:
    """An assistant message that calls tools carries them as `tool_calls` and no text: the
    `tool_start` records that follow say the same, so it is not shown."""
    lines = [json.dumps(r) for r in (
        {"type": "message", "msg": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "exec_shell", "arguments": "{}"}}]}},
        {"type": "tool_start", "call_id": "c1", "name": "exec_shell", "args": {"command": "ls"}},
    )]
    assert [(e.kind, e.text, e.who) for e in agentknit_entries(lines)] == [("tool", "ls", "exec_shell")]


def test_targets_come_from_the_cards() -> None:
    assert codex_targets([CODEX_CARD]) == {f"codex-{THREAD}": _lanes.Target(
        id=f"codex-{THREAD}", title="watch", host="ash", cwd="/home/m/watch", thread=THREAD,
        journal=ROLLOUT, pane=pane_of(CODEX_CARD["supportedInterfaces"][0]["url"]),
        started_at="2026-12-27T17:00:00+0100")}
    assert agentknit_targets([AK_CARD]) == {f"agentknit-{SID}": _lanes.Target(
        id=f"agentknit-{SID}", title="hud", host="ash", cwd="/home/m/hud", thread=SID,
        journal=JOURNAL, control=SOCKET,
        started_at="2026-12-27T17:00:00+0100")}
    assert codex_targets([AK_CARD]) == {} and agentknit_targets([CODEX_CARD]) == {}


def test_an_agentknit_target_needs_the_socket_path_and_the_session() -> None:
    # the URL names the socket by its path: without it there is nothing to talk to
    bare = card("hud", "agentknit", "ash", f"agentknit-control://ash/robert/{SID}")
    assert agentknit_targets([bare]) == {}
    # a socket in a session dir (`control.sock`): the card's own session says which one
    in_dir = card("hud", "agentknit", "ash", "agentknit-control://ash/robert//tmp/s/control.sock")
    assert agentknit_targets([in_dir]) == {f"agentknit-{SID}": _lanes.Target(
        id=f"agentknit-{SID}", title="hud", host="ash", cwd="/home/m/hud", thread=SID,
        journal="", control="/tmp/s/control.sock", started_at="2026-12-27T17:00:00+0100")}
    # the path is percent-encoded, as a URL is
    quoted = card("hud", "agentknit", "ash", "agentknit-control://ash/robert//tmp/s%20x/a_control.sock")
    assert agentknit_targets([quoted])[f"agentknit-{SID}"].control == "/tmp/s x/a_control.sock"


def test_a_card_without_its_rollout_is_no_codex_target() -> None:
    bare = card("watch", "codex", "ash", f"codex-queue://ash/robert/{THREAD}")
    assert codex_targets([bare]) == {}


def test_codex_lane_reads_the_rollout_and_queues_a_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", "/home/m")
    host = Host({ROLLOUT: rollout(item({"type": "message", "role": "user",
                                        "content": [{"type": "input_text", "text": "hi"}]}))})
    lane = CodexLane(host, "cedar")
    lane.feed([CODEX_CARD])
    rows = lane.rows()
    assert [(r.id, r.title, r.host, r.summary) for r in rows] == [
        (f"codex-{THREAD}", "watch", "ash", "codex · /home/m/watch")]
    assert [e.text for e in lane.read(f"codex-{THREAD}").entries] == ["hi"]
    assert host.ran[-1][:3] == ["ssh", "-o", "BatchMode=yes"]  # cedar → ash
    assert shlex.split(host.ran[-1][-1])[:3] == ["tail", "-c", str(_lanes.TAIL)]
    assert lane.send(f"codex-{THREAD}", "go on") == Sent()
    assert shlex.split(host.ran[-1][-1])[3:] == ["/home/m/bin/agents.py", THREAD, "go on"]


def test_codex_send_uses_the_real_cli_not_a_wrapper(monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host({})
    monkeypatch.setenv("HOME", "/home/m")
    monkeypatch.setenv("WAKE_CODEX", "/opt/codex --profile x")
    lane = CodexLane(host, "ash")
    lane.feed([CODEX_CARD])
    lane.send(f"codex-{THREAD}", "go on")
    script = shlex.split(host.ran[-1][-1])
    assert script[:3] == ["python3", "-c", _lanes.CODEX_QUEUE_SCRIPT]
    assert script[3:] == ["/home/m/bin/agents.py", THREAD, "go on"]
    assert "os.environ['WAKE_CODEX']" in script[2]  # the override is read on the host
    assert lane.transcript("codex-none") == []
    with pytest.raises(LookupError):
        lane.send("codex-none", "x")


def test_codex_send_finds_the_cli_on_the_sessions_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Codex CLI is looked for on the host of the session, not on the machine the TUI runs
    on: the paths found here (`~/.local/bin/node`, a codex.js under ~/no-backup) exist
    on no other host, and a send to hazelbranch failed on exactly that (2026-12-28). The
    command the host runs asks `wake.codex_exe` there, beside `agents.py` on every host."""
    monkeypatch.delenv("WAKE_CODEX", raising=False)
    seen: list[list[str]] = []
    monkeypatch.setenv("HOME", "/home/m")  # the path given to the host is this user's ~/bin

    def host(argv: list[str]) -> str:
        seen.append(argv)
        return ""  # codex queue says nothing on success
    lane = CodexLane(host, "ash")
    lane.feed([{**CODEX_CARD, "x-fleet": {**CODEX_CARD["x-fleet"], "host": "hazelbranch"}}])
    assert lane.send(f"codex-{THREAD}", "go on") == Sent()
    assert seen[-1][0] == "ssh" and seen[-1][7] == "hazelbranch"  # to the session's host
    script = seen[-1][-1]
    assert "import wake" in script and "codex_exe()" in script  # resolved there
    words = shlex.split(script)
    assert words[3:] == ["/home/m/bin/agents.py", THREAD, "go on"]  # the thread and the text travel
    assert "'--resume'" in words[2]  # and the queue command is built there
    assert "/home/robert/.local/bin/node" not in script  # nothing found here is sent there
    # the same host: no ssh
    lane = CodexLane(host, "ash")
    lane.feed([{**CODEX_CARD, "x-fleet": {**CODEX_CARD["x-fleet"], "host": "ash"}}])
    lane.send(f"codex-{THREAD}", "go on")
    assert seen[-1][0] == "sh"


def test_the_queue_script_runs_as_the_host_would_run_it(tmp_path: Path) -> None:
    """The script itself, run for real: a fake `wake.py` beside a fake `agents.py` names a fake
    Codex, and the script runs `queue` with the thread and the text it was given. The fake host
    of the other tests answers any command: it could not see a wrong `sys.argv` index."""
    (tmp_path / "wake.py").write_text(f"def codex_exe():\n    return [{str(tmp_path / 'codex')!r}]\n")
    (tmp_path / "agents.py").write_text("")
    (tmp_path / "codex").write_text('#!/bin/sh\necho "ran: $*"\n')
    (tmp_path / "codex").chmod(0o755)

    def run(*args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["python3", "-c", _lanes.CODEX_QUEUE_SCRIPT,
                               str(tmp_path / "agents.py"), *args],
                              capture_output=True, text=True, check=False,
                              env={**os.environ, **env})

    r = run("thread-1", "two words")
    assert (r.returncode, r.stdout) == (0, "ran: queue --thread thread-1 --message two words --resume\n")
    r = run("t", "x", WAKE_CODEX="/bin/echo --override")
    assert r.stdout == "--override queue --thread t --message x --resume\n"
    (tmp_path / "wake.py").write_text("def codex_exe():\n    return None\n")
    r = run("t", "x")
    assert (r.returncode, r.stderr.strip()) == (1, "codex not installed")


def test_a_missing_transcript_reads_as_empty() -> None:
    lane = CodexLane(Host({}), "ash")
    lane.feed([CODEX_CARD])
    assert lane.transcript(f"codex-{THREAD}") == []


def test_agentknit_lane_reads_the_journal_and_sends_over_the_control_socket() -> None:
    host = Host({JOURNAL: json.dumps({"type": "turn_start", "task": "hi"}) + "\n"})
    lane = AgentknitLane(host, "cedar")
    lane.feed([AK_CARD])
    assert [r.id for r in lane.rows()] == [f"agentknit-{SID}"]
    assert [e.text for e in lane.read(f"agentknit-{SID}").entries] == ["hi"]
    assert lane.send(f"agentknit-{SID}", "go on") == Sent()
    script = shlex.split(host.ran[-1][-1])
    assert script[:3] == ["python3", "-c", _lanes.CONTROL_SCRIPT]
    assert script[3] == SOCKET  # the socket's path on the host
    assert json.loads(script[4]) == {"cmd": "send", "message": "go on"}
    assert host.ran[-1][:3] == ["ssh", "-o", "BatchMode=yes"]


def test_a_refused_control_request_is_an_error() -> None:
    host = Host({}, reply='{"ok": false, "error": "unknown cmd"}\n')
    lane = AgentknitLane(host, "ash")
    lane.feed([AK_CARD])
    with pytest.raises(OSError, match="unknown cmd"):
        lane.send(f"agentknit-{SID}", "go on")


@pytest.mark.parametrize("command", ["/exit", "/quit", " /exit\n"])
def test_exit_ends_an_agentknit_session_and_is_no_prompt(command: str) -> None:
    host = Host({}, reply='{"ok": true, "state": "gone"}\n')
    lane, sid = AgentknitLane(host, "ash"), f"agentknit-{SID}"
    lane.feed([AK_CARD])
    sent = lane.send(sid, command)
    assert sent.left and not sent.echoed
    assert len(host.ran) == 1
    assert shlex.split(host.ran[0][-1])[2:4] == [_lanes.STOP_SCRIPT, SOCKET]
    assert not lane.has(sid) and lane.rows() == []
    lane.feed([AK_CARD])  # a census that began before it exited
    assert not lane.has(sid)
    again = json.loads(json.dumps(AK_CARD))
    again["x-fleet"]["started_at"] = "2026-12-28T09:00:00+0100"
    lane.feed([again])  # resumed: the same id, started later
    assert lane.has(sid)


def test_exit_during_a_turn_keeps_the_session_listed_until_it_is_gone() -> None:
    lane, sid = AgentknitLane(Host({}, reply='{"ok": true, "state": "busy"}'), "ash"), f"agentknit-{SID}"
    lane.feed([AK_CARD])
    sent = lane.send(sid, "/exit")
    assert not sent.left and not sent.echoed and "once its turn is over" in sent.note
    assert lane.has(sid)


@pytest.mark.parametrize(("reply", "error", "why"), [
    ('{"ok": true, "state": "ignored"}', NotSent, "too old"),
    ('{"ok": false, "error": "unknown cmd: \'stop\'"}', OSError, "unknown cmd"),
])
def test_an_exit_that_did_nothing_is_said(reply: str, error: type[Exception], why: str) -> None:
    lane, sid = AgentknitLane(Host({}, reply=reply), "ash"), f"agentknit-{SID}"
    lane.feed([AK_CARD])
    with pytest.raises(error, match=why):
        lane.send(sid, "/exit")
    assert lane.has(sid)


@pytest.mark.parametrize(("behaviour", "state"), [
    ("exits", "gone"), ("busy", "busy"), ("ignores", "ignored"), ("old", None)])
def test_the_stop_script_on_a_real_socket(tmp_path: Path, behaviour: str, state: str | None) -> None:
    path = tmp_path / "c.sock"
    server = socket.socket(socket.AF_UNIX)
    try:
        server.bind(str(path))
    except PermissionError:
        pytest.skip("this sandbox refuses unix sockets")
    server.listen()
    asked: list[str] = []

    def serve() -> None:
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn:
                cmd = json.loads(conn.makefile("rb").readline())["cmd"]
                asked.append(cmd)
                ok = cmd == "status" or behaviour != "old"
                conn.sendall((json.dumps({"ok": ok, "busy": behaviour == "busy"}) + "\n").encode())
            if behaviour == "exits" and asked.count("status") == 2:
                path.unlink()
                server.close()
                return
    threading.Thread(target=serve, daemon=True).start()
    try:
        out = subprocess.run([sys.executable, "-c", _lanes.STOP_SCRIPT, str(path), "1"],
                             capture_output=True, text=True, timeout=20, check=False)
    finally:
        server.close()
    assert out.returncode == 0, out.stderr
    said = json.loads(out.stdout)
    assert asked[0] == "stop" and said["ok"] is (state is not None) and said.get("state") == state


async def test_exit_in_the_tui_drops_the_agentknit_row() -> None:
    server = FakeServer()
    server.add_session("alpha")
    sid = f"agentknit-{SID}"
    app = app_on(server, AgentknitLane(Host({}, reply='{"ok": true, "state": "gone"}'), "ash"),
                 [AK_CARD])
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: sid in [r.id for r in app.rows])
        app._switch(sid)
        await pilot.press("m", *"/exit", "enter")
        await until(pilot, lambda: sid not in [r.id for r in app.rows])
        assert said(app, "left hud: it has exited")


def test_control_request_parses_the_reply() -> None:
    host = Host({}, reply='{"ok": true, "busy": false, "pending": 0, "session_id": "x"}\n')
    assert control_request(host, "ash", "ash", SOCKET, {"cmd": "status"}) == {
        "ok": True, "busy": False, "pending": 0, "session_id": "x"}
    assert host.ran == [["sh", "-c", shlex.join(["python3", "-c", _lanes.CONTROL_SCRIPT, SOCKET,
                                                 json.dumps({"cmd": "status"})])]]


def test_both_lanes_list_from_the_cards_they_are_given() -> None:
    cx, ak = lanes(Host({}), "ash", acp="")
    assert cx.rows() == ak.rows() == []  # no census yet: nothing is listed
    for lane in (cx, ak):
        lane.feed([CODEX_CARD, AK_CARD])
    assert [r.id for r in cx.rows()] == [f"codex-{THREAD}"]
    assert [r.id for r in ak.rows()] == [f"agentknit-{SID}"]
    for lane in (cx, ak):
        lane.feed([])  # a census that lists neither: both leave the list
    assert cx.rows() == ak.rows() == []


# --- the app on a lane -----------------------------------------------------------

async def until(pilot: object, cond: Callable[[], bool], timeout: float = 5.0) -> None:
    for _ in range(int(timeout / 0.05)):
        if cond():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not met")


def log_text(app: RemoteSessions) -> str:
    return "\n".join(line.text for line in app.query_one("#log", RichLog).lines)


def said(app: RemoteSessions, text: str) -> bool:
    return any(text in str(n.message) for n in app._notifications)


def app_on(server: FakeServer, lane: CodexLane | AgentknitLane,
           cards: list[Json]) -> RemoteSessions:
    """An app over *lane*, listed from *cards* as a census would give them."""
    lane.feed(cards)
    return RemoteSessions(server.client(), lambda: Credentials(OAUTH, TRUSTED), interval=60,
                          lanes=[lane])


async def test_a_codex_session_is_listed_read_and_sent_over_its_lane() -> None:
    server = FakeServer()
    claude = server.add_session("alpha")
    host = Host({ROLLOUT: rollout(item({"type": "message", "role": "user",
                                        "content": [{"type": "input_text", "text": "earlier"}]}))})
    sid = f"codex-{THREAD}"
    app = app_on(server, CodexLane(host, "ash"), [CODEX_CARD])
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == sid and sid in [r.id for r in app.rows])
        app._switch(sid)
        app._open(sid)
        await until(pilot, lambda: "earlier" in log_text(app))
        await pilot.press("m", *"go on", "enter")
        await until(pilot, lambda: any("codex_exe()" in a[-1] for a in host.ran))
        assert app.outbox == {sid: ["go on"]}  # until its transcript shows it
        assert not [e for e in server.sessions[claude].inbound if e["event_type"] == "user"]


async def test_an_agentknit_session_is_listed_read_and_sent_over_its_lane() -> None:
    server = FakeServer()
    server.add_session("alpha")
    host = Host({JOURNAL: json.dumps({"type": "turn_start", "task": "earlier"}) + "\n"})
    sid = f"agentknit-{SID}"
    app = app_on(server, AgentknitLane(host, "ash"), [AK_CARD])
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: sid in [r.id for r in app.rows])
        app._switch(sid)
        app._open(sid)
        await until(pilot, lambda: "earlier" in log_text(app))
        await pilot.press("m", *"go on", "enter")
        await until(pilot, lambda: any("socket.socket" in a[-1] for a in host.ran))
        assert app.outbox == {sid: ["go on"]}


async def test_the_list_names_the_harness_of_each_row() -> None:
    """The second line says what runs each session: `claude`, `codex`, `agentknit`. Before it, a Codex
    or an agentknit session could be told from a Claude one only by the line above the
    transcript."""
    from textual.widgets import DataTable
    server = FakeServer()
    server.add_session("alpha", connection_status="connected")
    host = Host({})
    cx, ak = lanes(host, "ash", acp="")
    cx.feed([CODEX_CARD])
    ak.feed([AK_CARD])
    app = RemoteSessions(server.client(), lambda: Credentials(OAUTH, TRUSTED), interval=60,
                         lanes=[cx, ak])
    async with app.run_test(size=(160, 40)) as pilot:
        table = app.query_one("#sessions", DataTable)
        await until(pilot, lambda: table.row_count == 3 and app.current is not None)
        rows = dict(str(table.get_row_at(i)[1]).split("\n") for i in range(3))
        assert {title: what.split(" · ")[0] for title, what in rows.items()} == {
            "alpha": "claude", "watch": "codex", "hud": "agentknit"}


async def test_a_claude_only_key_is_refused_on_a_lane_session() -> None:
    server = FakeServer()
    server.add_session("alpha")
    host = Host({})
    sid = f"codex-{THREAD}"
    app = app_on(server, CodexLane(host, "ash"), [CODEX_CARD])
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: sid in [r.id for r in app.rows])
        app._switch(sid)
        await pilot.press("i")
        await until(pilot, lambda: said(app, "no interrupt over this lane"))
        await pilot.press("e")
        await until(pilot, lambda: said(app, "this key is for Claude sessions only"))
        assert not [a for a in host.ran if "stat -c" not in a[-1]]  # only the look at its activity


async def test_a_failed_send_on_a_lane_gives_the_text_back() -> None:
    server = FakeServer()
    server.add_session("alpha")
    host = Host({}, reply='{"ok": false, "error": "boom"}\n')
    sid = f"agentknit-{SID}"
    app = app_on(server, AgentknitLane(host, "ash"), [AK_CARD])
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: sid in [r.id for r in app.rows])
        app._switch(sid)
        await pilot.press("m", *"go on", "enter")
        await until(pilot, lambda: said(app, "not sent: agentknit: control socket: boom"))
        await until(pilot, lambda: app.query_one("#msg", MessageBox).text == "go on")


async def test_a_lane_lists_from_the_census_the_app_ran_not_its_own(tmp_path: Path) -> None:
    """A lane never runs the census: one takes 15 to 45 s over ssh to every host, and
    `_show_rows` draws on the UI thread, so a lane that ran its own would freeze the TUI
    for that long on every poll. The lanes list from the cards of the census the app
    ran (`refresh_panes`), and a session the census no longer lists leaves the list."""
    server = FakeServer()
    server.add_session("alpha")
    host = Host({ROLLOUT: rollout(item({"type": "message", "role": "user",
                                        "content": [{"type": "input_text", "text": "earlier"}]}))})
    censuses: list[list[Json]] = [[CODEX_CARD, AK_CARD]]
    fleet = Fleet(cards=lambda: censuses[-1], state=tmp_path / "origins.json", run=host,
                  here="ash")
    app = RemoteSessions(server.client(), lambda: Credentials(OAUTH, TRUSTED), interval=60,
                         panes=fleet.census, restarter=fleet,
                         lanes=lanes(fleet.run, fleet.here, acp=""))
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: {f"codex-{THREAD}", f"agentknit-{SID}"} <=
                    {r.id for r in app.rows})
        assert fleet.cards is not _tmux.cards  # the lanes' cards are the fleet's, not a census run
        app._switch(f"codex-{THREAD}")
        app._open(f"codex-{THREAD}")
        await until(pilot, lambda: "earlier" in log_text(app))
        censuses.append([AK_CARD])  # the Codex session ended: the next census no longer lists it
        app.refresh_panes()
        await until(pilot, lambda: f"codex-{THREAD}" not in [r.id for r in app.rows])
        assert f"agentknit-{SID}" in [r.id for r in app.rows]
        await until(pilot, lambda: app.current == f"agentknit-{SID}")  # the cursor's new row
        assert "earlier" not in log_text(app)  # the transcript of the row that left is gone
        assert not [a for a in host.ran if "agents.py" in a[-1]]  # no census ran on a host


async def test_y_and_n_are_refused_on_a_lane_session() -> None:
    server = FakeServer()
    server.add_session("alpha")
    host = Host({})
    sid = f"agentknit-{SID}"
    app = app_on(server, AgentknitLane(host, "ash"), [AK_CARD])
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: sid in [r.id for r in app.rows])
        app._switch(sid)
        await pilot.press("y")
        await until(pilot, lambda: said(app, "this key is for Claude sessions only"))
        await pilot.press("n")
        await until(pilot, lambda: sum("this key is for Claude sessions only" in str(n.message)
                                       for n in app._notifications) == 2)
        assert not [a for a in host.ran if "stat -c" not in a[-1]]  # only the look at its activity


async def test_start_is_refused_on_a_lane_session(tmp_path: Path) -> None:
    server = FakeServer()
    server.add_session("alpha")
    host = Host({})
    sid = f"codex-{THREAD}"
    app = app_on(server, CodexLane(host, "ash"), [CODEX_CARD])
    reach(app, Fleet(cards=list, state=tmp_path / "origins.json", run=host, here="ash"))
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: sid in [r.id for r in app.rows])
        app._switch(sid)
        await pilot.press("s")
        await until(pilot, lambda: said(app, "this key is for Claude sessions only"))
        # nothing was started: no host was asked where a session ran (the sweep of the
        # Claude session that is disconnected is the app's own, not the key's)
        assert not [a for a in host.ran if "queue --thread" in a[-1] or "tmux" in a[-1]]


@pytest.mark.parametrize(("facts", "shown"), [
    ({"backend": "zai-glm-5-4"}, "💻 ash · 🧠 zai-glm-5-4"),
    ({"backend": "unknown"}, "💻 ash"),
    ({}, "💻 ash"),
])
def test_an_agentknit_row_names_its_model(facts: Json, shown: str) -> None:
    """The census gives an agentknit session's model as `x-fleet.backend`."""
    lane = _lanes.AgentknitLane(Host({}), "ash")
    lane.feed([{**AK_CARD, "x-fleet": {**AK_CARD["x-fleet"], **facts}}])
    row, = lane.rows()
    assert footer(row) == shown


@pytest.mark.parametrize(("lane", "card_"), [
    (CodexLane(Host({}), "ash"), CODEX_CARD),
    (_lanes.AgentknitLane(Host({}), "ash"), AK_CARD)])
def test_security_level_only_once_the_census_confirms_it(lane: _lanes.FileLane, card_: Json) -> None:
    cards = [{**card_, "x-fleet": {**card_["x-fleet"], "sandbox_activated": True,
                                   "sandbox_type": "nono", "sandbox_profile": "secure"}}]
    lane.feed(cards, confirmed=False)
    assert [r.security for r in lane.rows()] == [""]
    lane.feed(cards)
    assert [r.security for r in lane.rows()] == ["secure"]


def test_a_codex_row_does_not_take_its_backend_for_a_model() -> None:
    card_ = {**CODEX_CARD, "x-fleet": {**CODEX_CARD["x-fleet"], "backend": "codex"}}
    target, = codex_targets([card_]).values()
    assert target.model == ""


async def test_the_last_census_is_listed_until_this_one_is_done(tmp_path: Path) -> None:
    """2026-12-28: for the 30 s of the first census, no agentknit session was in the list."""
    state, host = tmp_path / "origins.json", Host({})
    earlier = Fleet(cards=lambda: [CODEX_CARD, AK_CARD], state=state, run=host, here="ash")
    earlier.census()
    done = threading.Event()

    def slow() -> list[Json]:
        assert done.wait(20)
        return [AK_CARD]  # the Codex session has ended since
    fleet = Fleet(cards=slow, state=state, run=host, here="ash")
    server = FakeServer()
    server.add_session("alpha")
    app = RemoteSessions(server.client(), lambda: Credentials(OAUTH, TRUSTED), interval=60,
                         panes=fleet.census, restarter=fleet,
                         lanes=lanes(fleet.run, fleet.here, acp=""))
    codex, ak = f"codex-{THREAD}", f"agentknit-{SID}"
    async with app.run_test(size=(120, 40)) as pilot:
        try:
            assert {r.id: r.state for r in app.rows} == {codex: "💤", ak: "💤"}
            for lane, sid in zip(app.agents.lanes[2:], (codex, ak), strict=True):
                with pytest.raises(LookupError, match="last start's census"):
                    lane.send(sid, "hi")  # `codex queue --resume` would start an ended session
        finally:
            done.set()
        await until(pilot, lambda: {r.id: r.state for r in app.rows}.get(ak) == "⚙️")
        assert codex not in {r.id for r in app.rows}
    assert Fleet(cards=list, state=state, run=host).remembered_cards() == [AK_CARD]


@pytest.mark.parametrize("text", [None, "", "{", '{"a": 1}', "[1]"])
def test_no_usable_remembered_census_is_an_empty_one(tmp_path: Path, text: str | None) -> None:
    if text is not None:
        (tmp_path / "census.json").write_text(text)
    assert Fleet(cards=list, state=tmp_path / "origins.json").remembered_cards() == []


# --- order and state ---------------------------------------------------------------

def turn(text: str) -> str:
    """An agentknit journal whose one turn ended on *text*."""
    return rollout({"type": "turn_start", "task": "x"},
                   {"type": "message", "msg": {"role": "assistant", "content": text}},
                   {"type": "turn_end"})


def ak(name: str, host: str = "ash") -> tuple[Json, str]:
    """A card of an agentknit session *name*, and its journal's path."""
    c = card(name, "agentknit", host, f"agentknit-control://{host}/robert//s/{name}_control.sock",
             read=(("agentknit-journal", f"/s/{name}_journal.jsonl"),))
    c["x-fleet"]["session"] = name
    return c, f"/s/{name}_journal.jsonl"


ASKS = "Need from you:\n- Q2.1: merge?"


@pytest.mark.parametrize(("kinds", "status"), [
    ([], "running"),
    ([("you", "x")], "running"),
    ([("you", "x"), ("assistant", ASKS)], "running"),  # the turn still runs
    ([("you", "x"), ("assistant", ASKS), ("turn", "")], "requires_action"),
    ([("you", "x"), ("assistant", "Done."), ("turn", "")], "idle"),
    ([("assistant", ASKS), ("turn", ""), ("you", "yes"), ("turn", "")], "idle"),  # answered
    ([("assistant", ASKS), ("turn", ""), ("you", "yes")], "running"),
])
def test_status_of_a_transcript(kinds: list[tuple[str, str]], status: str) -> None:
    assert _lanes.status_of([Entry(k, t) for k, t in kinds]) == status


def test_an_aborted_codex_turn_has_ended() -> None:
    lines = rollout(event({"type": "turn_aborted", "reason": "interrupted"})).splitlines()
    assert _lanes.status_of(codex_entries(lines)) == "idle"


def test_last_activity_is_the_files_mtime(tmp_path: Path) -> None:
    """Run for real: a missing file and a name with a space lose no other time."""
    files = [tmp_path / "a.jsonl", tmp_path / "gone.jsonl", tmp_path / "b c.jsonl"]
    for f, at in ((files[0], 1_000_000.25), (files[2], 2_000_000)):
        f.write_text("{}")
        os.utime(f, (at, at))
    targets = [_lanes.Target(f.stem, f.stem, "h", "/", f.stem, str(f)) for f in files]
    run = lambda argv: subprocess.run(argv, capture_output=True, text=True, check=True).stdout
    assert _lanes.last_activity(run, "h", targets) == {
        "a": "1970-01-12T13:46:40.250000+00:00", "b c": "1970-01-24T03:33:20+00:00"}


def test_look_reads_only_what_changed_and_keeps_what_it_cannot_reach() -> None:
    (a, fa), (b, fb) = ak("a"), ak("b", "willow")
    host = Host({fa: turn("Done."), fb: turn(ASKS)})
    host.times = {fa: 100, fb: 200}
    lane = AgentknitLane(host, "ash")
    lane.feed([a, b])
    seen = _lanes.look([lane], {})
    assert {k: v.status for k, v in seen.items()} == {
        "agentknit-a": "idle", "agentknit-b": "requires_action"}
    host.ran.clear()
    del host.times[fb]  # willow no longer answers
    assert _lanes.look([lane], seen) == seen
    assert not [r for r in host.ran if "tail -c" in r[-1]]
    assert len(host.ran) == 2  # one command per host


async def test_the_list_is_ordered_by_activity_with_what_needs_you_on_top() -> None:
    server = FakeServer()
    server.add_session("claude-asks", connection_status="connected", status_bucket="blocked",
                       last_event_at="2026-11-01T00:00:00Z")
    server.add_session("claude-done", connection_status="connected", status_bucket="completed",
                       last_event_at="1970-01-01T00:04:10Z")  # 250 s: among the lanes' own
    (old, f_old), (new, f_new), (asks, f_asks) = ak("old"), ak("new"), ak("asks")
    host = Host({f_old: turn("Done."), f_new: turn("Done."), f_asks: turn(ASKS),
                 ROLLOUT: rollout(event({"type": "task_complete"}))})
    host.times = {f_asks: 100, f_old: 200, ROLLOUT: 300, f_new: 400}
    cx, agentknit = lanes(host, "ash", acp="")
    cx.feed([CODEX_CARD])
    agentknit.feed([old, asks, new])
    app = RemoteSessions(server.client(), lambda: Credentials(OAUTH, TRUSTED), interval=60,
                         lanes=[cx, agentknit])

    def titles() -> list[str]:
        return [r.title for r in app.rows]
    async with app.run_test(size=(160, 40)) as pilot:
        await until(pilot, lambda: titles() == [
            "claude-asks", "asks", "new", "watch", "claude-done", "old"])
        host.times[f_old] = 500  # it works again: now the latest of all
        app.refresh_activity()
        await until(pilot, lambda: titles() == [
            "claude-asks", "asks", "old", "new", "watch", "claude-done"])
        host.files[f_asks] += rollout({"type": "turn_start", "task": "yes"})  # you answered
        host.times[f_asks] = 600
        app.refresh_activity()
        await until(pilot, lambda: titles() == [
            "claude-asks", "asks", "old", "new", "watch", "claude-done"])
