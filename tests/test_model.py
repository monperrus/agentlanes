from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from agentlanes import _model
from agentlanes._model import (
    Cache,
    Entry,
    asks_you,
    cache_after,
    last_assistant_text,
    render_event,
    select_sessions,
)
from ccrtui import _format
from ccrtui._format import age


def sess(sid: str, **kw: object) -> dict[str, object]:
    return {"id": sid, "title": sid, "environment_kind": "bridge", "status": "active",
            "connection_status": "connected", "worker_status": "idle", **kw}


def test_select_puts_latest_end_of_turn_first_and_hides_others() -> None:
    raw = [
        sess("done", status_bucket="completed", last_event_at="2026-11-10T10:00:00Z",
             created_at="2026-11-01T10:00:00Z"),
        sess("old", status="archived"),
        sess("cloud", environment_kind="byoc"),
        sess("ask", worker_status="requires_action", last_event_at="2026-11-01T00:00:00Z"),
        sess("blocked", status_bucket="blocked", last_event_at="2026-11-09T00:00:00Z",
             external_metadata={"post_turn_summary": {"needs_action": "Q1.1 pick"},
                                "context_usage": {"used_tokens": 250, "max_tokens": 1000}}),
    ]
    rows = select_sessions(raw)
    assert [r.id for r in rows] == ["done", "blocked", "ask"]
    assert (rows[0].state, rows[1].state, rows[2].state) == ("✅", "❓", "❓")
    assert rows[1].summary == "Q1.1 pick" and rows[1].context_pct == 25
    assert rows[0].created_at == "2026-11-01T10:00:00Z" and rows[2].created_at == ""
    assert [r.id for r in select_sessions(raw, show_archived=True)] == ["old"]


def test_asks_you() -> None:
    assert asks_you("done.\n\n**Need from you:**\n- Q34.1: investigate?")
    assert not asks_you("**Need from you**\n- None. Next is step 1.")
    assert not asks_you("**Answers**\n- Q3.1: yes\n\n**Need from you**\n- None")
    assert not asks_you("see FAQ1.2, Q3, Q4.x")
    assert asks_you("", None, "answer Q4.1, next check 04:00")
    assert not asks_you("", None, "")


def test_last_assistant_text_is_the_newest_with_text() -> None:
    def ev(n: int, typ: str, *blocks: dict[str, str]) -> dict[str, object]:
        return {"sequence_num": n, "payload": {"type": typ, "message": {"content": list(blocks)}}}
    text = {"type": "text", "text": ""}
    evs = [ev(3, "assistant", {"type": "tool_use", "name": "Bash"}),
           ev(1, "assistant", {**text, "text": "old"}),
           ev(2, "assistant", {**text, "text": "new"}, {**text, "text": "Q1.1"}),
           ev(4, "user", {**text, "text": "mine"})]
    assert last_assistant_text(evs) == "new\nQ1.1"
    assert last_assistant_text([]) == ""


def test_asking_idle_session_shows_as_blocked() -> None:
    raw = [sess("done", status_bucket="completed", last_event_at="2026-11-10T00:00:00Z"),
           sess("wait", status_bucket="review_ready", last_event_at="2026-11-09T00:00:00Z"),
           sess("ask", status_bucket="review_ready", last_event_at="2026-11-01T00:00:00Z")]
    rows = select_sessions(raw, asking={"ask", "done"})
    assert [(r.id, r.state) for r in rows] == [("done", "❓"), ("wait", "⏳"), ("ask", "❓")]


def test_order_is_end_of_turn_not_last_event() -> None:
    # "busy" has events after "idle" ended its turn, but its own turn ended earlier: an
    # event mid-turn does not move a session. "legacy" has no turn time: its last event.
    def turn(ms: int) -> dict[str, object]:
        return {"turn": {"ended_at": ms}}
    raw = [sess("busy", last_event_at="2026-11-10T12:00:00Z",
                external_metadata=turn(1794225600000)),  # 2026-11-09T12:00Z
           sess("idle", last_event_at="2026-11-10T00:00:00Z",
                external_metadata=turn(1794268800000)),  # 2026-11-10T00:00Z
           sess("legacy", last_event_at="2026-11-09T18:00:00Z")]
    rows = select_sessions(raw)
    assert [r.id for r in rows] == ["idle", "legacy", "busy"]
    assert rows[0].turn_ended_at == "2026-11-10T00:00:00+00:00"


def test_age() -> None:
    now = datetime(2026, 11, 10, 12, tzinfo=UTC)
    assert age("2026-11-10T11:57:00Z", now) == "3m"
    assert age("2026-11-08T11:00:00.123Z", now) == "2d"
    assert age("2026-11-10T12:00:00Z", now) == "now"
    assert age("", now) == ""


def ev(source: str, payload: Mapping[str, object]) -> dict[str, object]:
    return {"source": source, "event_type": payload["type"], "payload": payload,
            "sequence_num": "1"}


def test_render_user_sides() -> None:
    phone = ev("client", {"type": "user", "client_platform": "android",
                          "message": {"role": "user", "content": "go"}})
    assert render_event(phone) == [Entry("you", "go", who="android")]
    peer = ev("client", {"type": "user", "message": {"content": (
        '<cross-session-message from="bridge:x" from-name="mev-go" from-mode="bypass">\n'
        "hello there\n</cross-session-message>")}})
    assert render_event(peer) == [Entry("peer", "hello there", who="mev-go")]
    typed = ev("worker", {"type": "user", "message": {"content": [
        {"type": "text", "text": "fix it"}]}})
    assert render_event(typed) == [Entry("prompt", "fix it")]


def test_slash_command_shows_as_typed_and_its_expansion_not_at_all() -> None:
    # as Claude Code 2.1.353 recorded `/simplify hello` typed into its pane (seen live)
    cmd = ev("worker", {"type": "user", "origin": {"kind": "human"}, "message": {"content": (
        "<command-message>simplify</command-message>\n<command-name>/simplify</command-name>\n"
        "<command-args>hello</command-args>")}})
    assert render_event(cmd) == [Entry("prompt", "/simplify hello")]
    bare = ev("worker", {"type": "user", "message": {"content": (
        "<command-name>/compact</command-name>\n<command-args></command-args>")}})
    assert render_event(bare) == [Entry("prompt", "/compact")]
    skill = ev("worker", {"type": "user", "isSynthetic": True, "message": {"content": [
        {"type": "text", "text": "Review target: `hello`\n..."}]}})
    assert render_event(skill) == []
    plain = ev("worker", {"type": "user", "message": {"content": "what is <command-name>?"}})
    assert render_event(plain) == [Entry("prompt", "what is <command-name>?")]


def test_render_tool_round_trip() -> None:
    call = ev("worker", {"type": "assistant", "message": {"content": [
        {"type": "thinking", "thinking": "", "signature": "c2ln"},
        {"type": "text", "text": "Running."},
        {"type": "tool_use", "name": "Bash", "input": {"command": "make\nmake test"}}]}})
    assert render_event(call) == [Entry("assistant", "Running."),
                                  Entry("tool", "make\nmake test", who="Bash")]
    res = ev("worker", {"type": "user", "message": {"content": [
        {"type": "tool_result", "is_error": True, "content": "boom"}]}})
    assert render_event(res) == [Entry("error", "boom")]


def test_readable_thinking_is_shown_and_encrypted_thinking_is_not() -> None:
    text = "The pins match, so the lock file is fine.\n\nNext: the tests."
    said = ev("worker", {"type": "assistant", "message": {"content": [
        {"type": "thinking", "thinking": f"\n{text}\n", "signature": "c2ln"},
        {"type": "text", "text": "Running."}]}})
    assert render_event(said) == [Entry("thinking", text), Entry("assistant", "Running.")]
    for block in ({"type": "thinking", "thinking": "", "signature": "c2ln"},
                  {"type": "thinking", "thinking": " \n"}, {"type": "thinking"},
                  {"type": "thinking", "thinking": None},
                  {"type": "redacted_thinking", "data": "c2ln"}):
        assert render_event(ev("worker", {"type": "assistant", "message": {
            "content": [block]}})) == []


def bash_call(tid: str, command: str) -> dict[str, object]:
    return ev("worker", {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": command}}]}})


def result(tid: str, text: str) -> dict[str, object]:
    return ev("worker", {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": text}]}})


def test_bash_shows_full_command_and_three_output_lines() -> None:
    tools: dict[str, str] = {}
    long = "grep -rn " + "x" * 300 + " . && \\\n  wc -l"
    assert render_event(bash_call("t1", long), tools) == [Entry("tool", long, who="Bash")]
    out = "1\n2\n3\n4\n5"
    assert render_event(result("t1", out), tools) == [Entry("result", "1\n2\n3  … (+2 lines)")]
    assert render_event(result("t1", "a\nb"), tools) == [Entry("result", "a\nb")]


def test_bash_heredoc_clipped_after_its_opening_line() -> None:
    tools: dict[str, str] = {}
    cmd = "cd repo && python - <<'EOF'\nimport os\nprint(os.getcwd())\nEOF\necho done"
    assert render_event(bash_call("t1", cmd), tools) == [
        Entry("tool", "cd repo && python - <<'EOF'  … (+4 lines)", who="Bash")]
    assert render_event(bash_call("t2", "cat x <<< 'here'"), tools)[0].text == "cat x <<< 'here'"


def test_other_tools_keep_one_line() -> None:
    tools: dict[str, str] = {}
    read = ev("worker", {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "r1", "name": "Read", "input": {"file_path": "/a"}}]}})
    render_event(read, tools)
    assert render_event(result("r1", "1\n2\n3"), tools) == [Entry("result", "1  … (+2 lines)")]
    assert render_event(result("unknown", "1\n2"), tools) == [Entry("result", "1  … (+1 lines)")]


def test_render_skips_protocol_noise() -> None:
    for p in ({"type": "system", "subtype": "init"}, {"type": "rate_limit_event"},
              {"type": "control_request", "request": {"subtype": "initialize"}},
              {"type": "control_response", "response": {}},
              {"type": "system", "subtype": "task_started", "ambient": True}):
        assert render_event(ev("client", p)) == [] and render_event(ev("worker", p)) == []


def test_render_permission_and_interrupt() -> None:
    perm = ev("worker", {"type": "control_request", "request": {
        "subtype": "can_use_tool", "tool_name": "Bash", "input": {"command": "rm -rf build"}}})
    assert render_event(perm) == [Entry("permission", "rm -rf build", who="Bash")]
    stop = ev("client", {"type": "control_request", "request": {"subtype": "interrupt"}})
    assert render_event(stop)[0].kind == "you"


def test_permission_lifecycle() -> None:
    from agentlanes._model import track_permission

    pending: dict[str, object] = {}
    ask = ev("worker", {"type": "control_request", "request_id": "r1", "request": {
        "subtype": "can_use_tool", "tool_name": "Bash", "tool_use_id": "tu1",
        "input": {"command": "ls"}}})
    track_permission(pending, ask)  # type: ignore[arg-type]
    assert list(pending) == ["r1"]
    track_permission(pending, ev("worker", {  # type: ignore[arg-type]
        "type": "control_response", "response": {"request_id": "other"}}))
    assert list(pending) == ["r1"]
    track_permission(pending, ev("client", {  # type: ignore[arg-type]
        "type": "control_response", "response": {"request_id": "r1"}}))
    assert pending == {}
    track_permission(pending, ask)  # type: ignore[arg-type]
    track_permission(pending, ev("worker", {  # type: ignore[arg-type]
        "type": "control_cancel_request", "request_id": "r1"}))
    assert pending == {}, "answered in the terminal"


def test_allow_deny_and_question_answers() -> None:
    from agentlanes._model import Permission, allow, answer_for, deny

    p = Permission("r1", "Bash", "tu1", {"command": "ls"})
    assert allow(p) == {"behavior": "allow", "toolUseID": "tu1", "tool_name": "Bash",
                        "updatedInput": {"command": "ls"}}
    assert deny(p, "no")["message"] == "no" and deny(p, "")["message"]
    q = {"question": "Which?", "options": [{"label": "A"}, {"label": "B"}, {"label": "C"}]}
    assert answer_for(q, "2") == "B"
    assert answer_for(q, "1,3") == "1,3", "several numbers only for multiSelect"
    assert answer_for({**q, "multiSelect": True}, "1, 3") == "A, C"
    assert answer_for(q, "9") == "9" and answer_for(q, " my own ") == "my own"
    qa = Permission("r2", "AskUserQuestion", "tu2", {"questions": [q]})
    assert qa.is_question and qa.describe() == "Which?"
    assert allow(qa, {"Which?": "B"})["updatedInput"] == {
        "questions": [q], "answers": {"Which?": "B"}, "annotations": {}}


def test_every_bucket_has_an_emoji() -> None:
    raw = [sess(b, status_bucket=b, last_event_at=f"2026-11-0{i}T00:00:00Z")
           for i, b in enumerate(["completed", "working", "review_ready", "failed", "blocked",
                                  "something_new", ""], 1)]
    rows = select_sessions(raw)
    assert [(r.id, r.state) for r in rows] == [
        ("", "❔"), ("something_new", "❔"), ("blocked", "❓"), ("failed", "❌"),
        ("review_ready", "⏳"), ("working", "⚙️"), ("completed", "✅")]


def _reply(n: int, at: str, **more: object) -> dict[str, Any]:
    usage = {"cache_read_input_tokens": 200_000, "cache_creation_input_tokens": 600,
             "cache_creation": {"ephemeral_1h_input_tokens": 600, "ephemeral_5m_input_tokens": 0}}
    return {"sequence_num": str(n), "created_at": at, "source": "worker",
            "payload": {"type": "assistant", "message": {"usage": usage}, **more}}


def _compacted(n: int) -> dict[str, Any]:  # as the API gives it, seen live
    return {"sequence_num": str(n), "created_at": "2027-01-01T10:54:00Z", "source": "worker",
            "payload": {"type": "system", "subtype": "compact_boundary",
                        "compact_metadata": {"pre_tokens": 325522, "post_tokens": 20052}}}


def test_cache_after_replies_and_compactions() -> None:
    first = cache_after([_reply(1, "2027-01-01T10:00:00Z")], Cache())
    assert first == Cache("2027-01-01T11:00:00+00:00")
    assert cache_after([], first) == first, "only init events since: nothing changed"
    handed = cache_after([_compacted(2)], first)
    assert handed == Cache(first.until, 20052)
    assert cache_after([_compacted(2), _reply(1, "2027-01-01T10:00:00Z")], Cache()) == handed
    assert cache_after([_reply(3, "2027-01-01T12:00:00Z")], handed) == Cache(
        "2027-01-01T13:00:00+00:00"), "the summary was sent, and is the cached context now"


def test_cache_after_ignores_what_is_no_reply_of_the_main_agent() -> None:
    sub = _reply(2, "2027-01-01T12:00:00Z", parent_tool_use_id="toolu_1")
    synthetic = _reply(3, "2027-01-01T12:00:00Z", message={"usage": {"input_tokens": 0}})
    assert cache_after([sub, synthetic], Cache("x", 5)) == Cache("x", 5)


def test_cache_of_five_minutes() -> None:
    short = _reply(1, "2027-01-01T10:00:00Z", message={"usage": {
        "cache_creation_input_tokens": 9, "cache_creation": {"ephemeral_5m_input_tokens": 9}}})
    assert cache_after([short], Cache()).until == "2027-01-01T10:05:00+00:00"


@pytest.mark.parametrize(("cache", "icon", "said"), [
    (Cache(), "", ""),
    (Cache("2027-01-01T12:42:30+00:00"), "", "🔥 cached 42m"),
    (Cache("2027-01-01T12:00:00+00:00"), "🧊", "🧊 not cached, rewrites 238k"),  # the boundary
    (Cache("2027-01-01T11:00:00+00:00", 20052), "📝", "📝 handed off, 20k summary"),
    (Cache("2027-01-01T12:05:00+00:00", 0), "📝", "📝 handed off"),
])
def test_cache_shown(cache: Cache, icon: str, said: str) -> None:
    now = datetime(2027, 1, 1, 12, tzinfo=UTC)
    row = replace(_model.session_row({"id": "s", "external_metadata": {
        "context_usage": {"used_tokens": 238405, "max_tokens": 400000}}}), cache=cache)
    assert _format.cache_icon(cache, now) == icon and _format.cache_state(row, now) == said
    assert _format.footer(row, now=now) == " · ".join(
        x for x in ("ctx 238k/400k (60%)", said) if x)


def test_footer_line() -> None:
    d = {"id": "s", "x_host": "willow", "config": {"model": "claude-opus-5-5"},
         "external_metadata": {
        "model": "claude-opus-5-6", "container_cc_version": "2.1.354",
        "context_usage": {"used_tokens": 88983, "max_tokens": 1000000}}}
    assert _format.footer(_model.session_row(d)) == (
        "💻 willow · 🧠 opus-5-6 · ctx 89k/1M (9%)")
    assert _format.footer(_model.session_row({"id": "s"})) == ""


@pytest.mark.parametrize(("facts", "level", "sandboxed", "shown"), [
    ((True, "nono", "secure"), "secure", True, "🔒 secure"),
    ((True, "nono", None), "nono", True, "🔒 nono"),
    ((True, "bwrap", None), "bwrap", True, "🔒 bwrap"),
    ((True, "codex", "workspace-write"), "codex workspace-write", True, "🔒 codex workspace-write"),
    ((True, "claude-code", None), "claude-code", True, "🔒 claude-code"),
    ((False, None, None), "no-sandbox", False, "🔓 no-sandbox"),
    ((None, None, None), "", False, ""),
])
def test_security_level(facts: tuple[Any, ...], level: str, sandboxed: bool, shown: str) -> None:
    x = dict(zip(("sandbox_activated", "sandbox_type", "sandbox_profile"), facts, strict=True))
    assert _model.security_level(x) == level
    row = _model.session_row({"id": "s", "x_security": level})
    assert row.sandboxed is sandboxed and _format.footer(row) == shown
    assert _model.security_level({}) == "", "a census that says nothing of it"


def test_tokens() -> None:
    assert [_format.tokens(n) for n in (0, 999, 1000, 999_499, 999_500, 1_240_000)] == [
        "0", "999", "1k", "999k", "1M", "1.2M"]


def test_a_session_nobody_wrote_to_waits_on_nothing() -> None:
    raw: _model.Json = {"id": "cse_1", "status_bucket": "review_ready", "connection_status": "connected",
           "external_metadata": {"context_usage": {"used_tokens": 0, "max_tokens": 1000000}}}
    assert _model.session_row(raw).state == "🆕"
    used = {**raw, "external_metadata": {"context_usage": {"used_tokens": 9}}}
    assert _model.session_row(used).state == "⏳", "a session older than the `turn` field"
    cleared = {**raw, "external_metadata": {**raw["external_metadata"], "turn": {"ended_at": 1}}}
    assert _model.session_row(cleared).state == "⏳"
    assert _model.session_row({**raw, "external_metadata": {}}).state == "⏳", "not known"
    assert _model.session_row({**raw, "status_bucket": "blocked"}).state == "❓"


def test_last_text_is_the_last_message_or_the_screen() -> None:
    from agentlanes import Reading, View
    said = (Entry("assistant", "first"), Entry("assistant", "last"), Entry("tool", "ls"))
    assert Reading(said).last_text == "last"
    assert Reading(view=View(True, screen="❯ ")).last_text == "❯ "
    assert Reading().last_text == ""
