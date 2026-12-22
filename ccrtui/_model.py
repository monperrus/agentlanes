"""Pure views over the Remote Control API data: session rows and transcript entries.

No I/O here, so every rendering rule is unit-testable from canned JSON.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

Json = dict[str, Any]

# status_bucket → emoji. review_ready is a turn Claude Code's classifier calls "working":
# the agent ended it waiting on something it started (CI, a wake, a job) and will go on
# by itself.
BUCKETS: dict[str, str] = {
    "blocked": "❓",
    "failed": "❌",
    "review_ready": "⏳",
    "working": "⚙️",
    "in_progress": "⚙️",
    "completed": "✅",
}
UNKNOWN_BUCKET = "❔"  # a status_bucket this TUI does not know yet

QUESTION_ID = re.compile(r"\bQ\d+\.\d+\b")  # `Q4.1`, as the end-of-turn "Need from you" asks


def asks_you(last_text: str, *summary: str | None) -> bool:
    """A question id after the last "Need from you" of the session's last message, or
    anywhere in its summary lines. Claude Code's end-of-turn classifier files a turn
    that asks you something but also says it will re-check on its own as "working"
    (review_ready); the TUI shows such a session as blocked."""
    i = last_text.rfind("Need from you")
    if i >= 0 and QUESTION_ID.search(last_text, i):
        return True
    return any(QUESTION_ID.search(t or "") for t in summary)


def last_assistant_text(events: list[Json]) -> str:
    """Text of the newest assistant message among *events* (any order by seq)."""
    for ev in sorted(events, key=seq, reverse=True):
        p = ev.get("payload") or {}
        if p.get("type") != "assistant":
            continue
        text = "\n".join(b.get("text", "") for b in p.get("message", {}).get("content") or []
                         if b.get("type") == "text")
        if text.strip():
            return text
    return ""


@dataclass(frozen=True)
class SessionRow:
    id: str
    title: str
    connected: bool
    archived: bool
    worker_status: str
    bucket: str
    summary: str
    last_event_at: str
    context_pct: int | None
    created_at: str = ""
    account: str = ""  # label of the account it belongs to; "" when there is only one
    host: str = ""  # host it runs or last ran on, per the census; "" when unknown
    turn_ended_at: str = ""  # ISO time its last turn ended; last_event_at when unknown
    model: str = ""  # `claude-opus-5-6`; "" when unknown
    cc_version: str = ""  # Claude Code's version, `2.1.354`; "" when unknown
    context_used: int = 0  # tokens
    context_max: int = 0  # tokens; 0 when unknown
    last_compaction: str = ""  # uuid of its newest compact_boundary event; "" if none known

    @property
    def where(self) -> str:
        """`hazelbra@willow`: account and host, each left out when unknown."""
        return "@".join(x for x in (self.account, self.host) if x)

    @property
    def state(self) -> str:
        if self.worker_status == "requires_action":
            return "✋"
        if self.worker_status == "running":
            return "⚙️"
        return BUCKETS.get(self.bucket, UNKNOWN_BUCKET)

    @property
    def stopped(self) -> bool:
        """Not archived and no Claude Code process connected to claude.ai (one may still run:
        `_diagnose` asks its host)."""
        return not self.connected and not self.archived


def session_row(d: Json) -> SessionRow:
    meta = d.get("external_metadata") or {}
    pts = meta.get("post_turn_summary") or {}
    usage = meta.get("context_usage") or {}
    pct = None
    if usage.get("max_tokens"):
        pct = round(100 * int(usage.get("used_tokens", 0)) / int(usage["max_tokens"]))
    return SessionRow(
        id=d["id"],
        title=d.get("title") or d["id"],
        connected=d.get("connection_status") == "connected",
        archived=d.get("status") == "archived",
        worker_status=str(d.get("worker_status") or ""),
        bucket=str(d.get("status_bucket") or ""),
        summary=pts.get("needs_action") or pts.get("status_detail") or "",
        last_event_at=d.get("last_event_at") or d.get("updated_at") or "",
        context_pct=pct,
        created_at=d.get("created_at") or "",
        account=d.get("x_account") or "",
        host=d.get("x_host") or "",
        turn_ended_at=turn_ended_at(d),
        model=meta.get("model") or (d.get("config") or {}).get("model") or "",
        cc_version=meta.get("container_cc_version") or "",
        context_used=int(usage.get("used_tokens") or 0),
        context_max=int(usage.get("max_tokens") or 0),
        last_compaction=usage.get("after_boundary") or "",
    )


def tokens(n: int) -> str:
    """`950`, `89k`, `1M`, `1.2M`."""
    if n < 1000:
        return str(n)
    return f"{n / 1000:.0f}k" if n < 999_500 else f"{round(n / 1e6, 1):g}M"


def compaction_ids(events: list[Json]) -> set[str]:
    """uuids of the compactions among *events*: Claude Code sends one `compact_boundary`
    each time it replaces a full context by its summary."""
    out = set()
    for ev in events:
        p = ev.get("payload") or {}
        if p.get("type") == "system" and p.get("subtype") == "compact_boundary":
            out.add(str(p.get("uuid") or seq(ev)))
    return out


def footer(r: SessionRow, compactions: int, counted: bool) -> str:
    """The line under the message box: model, Claude Code version, context size and
    compactions (`≥` until the whole history is *counted*). What is unknown is left out."""
    parts = []
    if r.model:
        parts.append(f"🧠 {r.model.removeprefix('claude-')}")
    if r.cc_version:
        parts.append(f"CC {r.cc_version}")
    if r.context_max:
        parts.append(f"ctx {tokens(r.context_used)}/{tokens(r.context_max)} ({r.context_pct}%)")
    n = max(compactions, 1 if r.last_compaction else 0)
    parts.append(f"{'' if counted else '≥'}{n} compaction{'' if n == 1 else 's'}")
    return " · ".join(parts)


def turn_ended_at(d: Json) -> str:
    """ISO time the session's last turn ended (`external_metadata.turn.ended_at`, epoch
    ms); its last event when the API does not say, as for sessions older than the field."""
    ms = ((d.get("external_metadata") or {}).get("turn") or {}).get("ended_at")
    if isinstance(ms, int | float):
        return datetime.fromtimestamp(ms / 1000, UTC).isoformat()
    return d.get("last_event_at") or d.get("updated_at") or ""


def select_sessions(raw: list[Json], show_archived: bool = False,
                    asking: Collection[str] = ()) -> list[SessionRow]:
    """Remote Control sessions (environment_kind bridge), the latest end of turn first. A
    review_ready session whose id is in *asking* (see `asks_you`) counts as blocked."""
    rows = [session_row(d) for d in raw if d.get("environment_kind") == "bridge"]
    rows = [replace(r, bucket="blocked") if r.bucket == "review_ready" and r.id in asking
            else r for r in rows]
    rows = [r for r in rows if r.archived == show_archived]
    rows.sort(key=lambda r: _instant(r.turn_ended_at), reverse=True)
    return rows


def _instant(iso: str) -> datetime:
    """*iso* as an aware datetime, to compare `...Z` and `+00:00` spellings; unparsable
    sorts oldest."""
    try:
        t = datetime.fromisoformat(iso)
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def age(iso: str, now: datetime | None = None) -> str:
    """'3m', '5h', '2d' since an ISO timestamp; '' if unparsable."""
    try:
        t = datetime.fromisoformat(iso)
    except ValueError:
        return ""
    s = ((now or datetime.now(UTC)) - t).total_seconds()
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{int(s // n)}{unit}"
    return "now"


# --- transcript ---------------------------------------------------------------

@dataclass(frozen=True)
class Entry:
    """One transcript item. kind ∈ you | peer | prompt | assistant | tool | result |
    error | task | permission | turn."""

    kind: str
    text: str
    who: str = ""


_XSESSION = re.compile(r'<cross-session-message[^>]*from-name="([^"]*)"[^>]*>\s*(.*?)\s*'
                       r'(?:</cross-session-message>|$)', re.DOTALL)
_COMMAND = re.compile(r"<command-name>\s*(/[^<]*?)\s*</command-name>")
_COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text")
    return ""


def tool_summary(inp: Json) -> str:
    """The one argument that says what a tool call does."""
    for key in ("command", "file_path", "pattern", "url", "query", "description", "prompt",
                "message", "path"):
        v = inp.get(key)
        if isinstance(v, str) and v:
            return v
    return json.dumps(inp, ensure_ascii=False)


def _clip(s: str, lines: int = 1, width: int = 200) -> str:
    out = s.strip().splitlines()[:lines] or [""]
    clipped = "\n".join(x[:width] for x in out)
    more = len(s.strip().splitlines()) - lines
    return clipped + (f"  … (+{more} lines)" if more > 0 else "")


_HEREDOC = re.compile(r"<<-?\s*['\"]?\w+")  # `<<EOF`, `<<-'EOF'`; not the `<<<` here-string
BASH_RESULT_LINES = 3


def bash_command(cmd: str) -> str:
    """A Bash call in full, except a heredoc body: clipped after the line that opens it."""
    lines = cmd.strip().splitlines()
    for i, line in enumerate(lines):
        if _HEREDOC.search(line.replace("<<<", "")):
            return _clip(cmd, lines=i + 1, width=len(max(lines, key=len)))
    return cmd.strip()


def _call(name: str, inp: Json) -> str:
    cmd = inp.get("command")
    if name == "Bash" and isinstance(cmd, str) and cmd:
        return bash_command(cmd)
    return _clip(tool_summary(inp))


def _user(payload: Json, source: str, tools: dict[str, str]) -> list[Entry]:
    content = payload.get("message", {}).get("content")
    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result"
                                         for b in content):
        out = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                text = _text_of(b.get("content"))
                n = BASH_RESULT_LINES if tools.get(b.get("tool_use_id", "")) == "Bash" else 1
                out.append(Entry("error" if b.get("is_error") else "result", _clip(text, n)))
        return out
    if payload.get("isSynthetic"):
        return []  # what Claude Code adds itself: a skill's expanded text, a command's output
    text = _text_of(content)
    if not text.strip():
        return []
    cmd = _COMMAND.search(text)
    if cmd:  # a slash command, as Claude Code records it: shown as it was typed
        args = _COMMAND_ARGS.search(text)
        text = f"{cmd.group(1)} {args.group(1).strip() if args else ''}".rstrip()
    m = _XSESSION.search(text)
    if m:
        return [Entry("peer", m.group(2), who=m.group(1))]
    if source == "client":
        return [Entry("you", text, who=payload.get("client_platform", ""))]
    return [Entry("prompt", text)]


def render_event(ev: Json, tools: dict[str, str] | None = None) -> list[Entry]:
    """Transcript entries for one GET …/events item; [] for protocol noise. *tools*
    (tool_use id → tool name) is filled by calls and read by results, which carry only
    the id: pass the same dict for a whole transcript, in event order."""
    tools = {} if tools is None else tools
    p = ev.get("payload") or {}
    t = p.get("type")
    source = ev.get("source", "")
    if t == "user":
        return _user(p, source, tools)
    if t == "assistant":
        out = []
        for b in p.get("message", {}).get("content") or []:
            if b.get("type") == "text" and b.get("text", "").strip():
                out.append(Entry("assistant", b["text"]))
            elif b.get("type") == "tool_use":
                name = b.get("name", "")
                if b.get("id"):
                    tools[b["id"]] = name
                out.append(Entry("tool", _call(name, b.get("input") or {}), who=name))
        return out
    if t == "result":
        return [Entry("turn", p.get("subtype", ""))]
    if t == "system" and p.get("subtype") == "task_started" and not p.get("ambient"):
        return [Entry("task", p.get("description", ""), who="started")]
    if t == "control_request" and source == "worker":
        req = p.get("request") or {}
        if req.get("subtype") == "can_use_tool":
            name = req.get("tool_name", "")
            return [Entry("permission", _call(name, req.get("input") or {}), who=name)]
    if (t == "control_request" and source == "client"
            and (p.get("request") or {}).get("subtype") == "interrupt"):
        return [Entry("you", "⏹ interrupt", who="")]
    return []


def seq(ev: Json) -> int:
    return int(ev.get("sequence_num") or 0)


# --- permission prompts ---------------------------------------------------------

@dataclass(frozen=True)
class Permission:
    """A worker `can_use_tool` request still waiting for an answer."""

    request_id: str
    tool_name: str
    tool_use_id: str
    input: Json

    @property
    def is_question(self) -> bool:
        return self.tool_name == "AskUserQuestion"

    @property
    def questions(self) -> list[Json]:
        q = self.input.get("questions")
        return [x for x in q if isinstance(x, dict)] if isinstance(q, list) else []

    def describe(self) -> str:
        if self.is_question:
            return " / ".join(q.get("question", "") for q in self.questions)
        return _clip(tool_summary(self.input))


def track_permission(pending: dict[str, Permission], ev: Json) -> None:
    """Update *pending* (by request_id) with one event: a worker `can_use_tool` opens a
    request; any `control_response` (phone or terminal) or `control_cancel_request`
    with its request_id closes it."""
    p = ev.get("payload") or {}
    t = p.get("type")
    if t == "control_request" and ev.get("source") == "worker":
        req = p.get("request") or {}
        if req.get("subtype") == "can_use_tool" and p.get("request_id"):
            pending[p["request_id"]] = Permission(p["request_id"], req.get("tool_name", ""),
                                                  req.get("tool_use_id", ""),
                                                  req.get("input") or {})
    elif t == "control_response":
        pending.pop((p.get("response") or {}).get("request_id", ""), None)
    elif t == "control_cancel_request":
        pending.pop(p.get("request_id", ""), None)


def allow(perm: Permission, answers: dict[str, str] | None = None) -> Json:
    """`can_use_tool` answer, as the phone sends it (✅ seen live). *answers* fills an
    AskUserQuestion: question text → chosen label or free text."""
    updated = dict(perm.input)
    if answers is not None:
        updated["answers"] = answers
        updated.setdefault("annotations", {})
    return {"behavior": "allow", "toolUseID": perm.tool_use_id, "tool_name": perm.tool_name,
            "updatedInput": updated}


def deny(perm: Permission, message: str) -> Json:
    return {"behavior": "deny", "toolUseID": perm.tool_use_id, "tool_name": perm.tool_name,
            "message": message or "The user denied this from ccremote-tui."}


def answer_for(question: Json, reply: str) -> str:
    """'2' → label of option 2; '1,3' → labels joined (multiSelect); anything else is
    free text."""
    opts = [o.get("label", "") for o in question.get("options") or [] if isinstance(o, dict)]
    parts = [x.strip() for x in reply.split(",")]
    numbers = all(x.isdigit() and 1 <= int(x) <= len(opts) for x in parts)
    if numbers and (len(parts) == 1 or question.get("multiSelect")):
        return ", ".join(opts[int(x) - 1] for x in parts)
    return reply.strip()
