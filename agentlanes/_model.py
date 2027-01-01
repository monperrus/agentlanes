"""Pure views over the Remote Control API data: session rows and transcript entries.

No I/O here, so every rendering rule is unit-testable from canned JSON.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from ._ending import asks, names_open

Json = dict[str, Any]

LEAVE = ("/exit", "/quit")  # for a lane to act on where the agent would take them as a prompt
NO_SANDBOX = "no-sandbox"  # the security level of a session that nothing confines
UNCONFIRMED = "💤"  # a remembered session the running census has not found yet
NEEDS_YOU = "❓"  # it needs your attention: an open prompt, or a turn that ended asking you

# status_bucket → emoji. review_ready is a turn Claude Code's classifier calls "working":
# the agent ended it waiting on something it started (CI, a wake, a job) and will go on
# by itself.
BUCKETS: dict[str, str] = {
    "blocked": NEEDS_YOU,
    "failed": "❌",
    "review_ready": "⏳",
    "working": "⚙️",
    "in_progress": "⚙️",
    "completed": "✅",
    "new": "🆕",  # ours, see `never_used`
}
UNKNOWN_BUCKET = "❔"  # a status_bucket not known here yet

# Buckets of a turn that ended without Claude Code noticing a question: its last message is
# read. The end-of-turn classifier files a turn that asks you something as review_ready when
# it also says it will re-check on its own, and as completed when it mostly reports work.
MAY_ASK = ("review_ready", "completed")


def asks_you(last_text: str, *summary: str | None) -> bool:
    """A question in the session's last message (`_ending.asks`), or an open question id
    anywhere in its *summary* lines."""
    return asks(last_text) or any(names_open(t or "") for t in summary)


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
class Cache:
    """What the next message to an idle Claude session finds of its context."""

    until: str = ""  # ISO time its prompt cache expires, if nothing reads it again; "" unknown
    # Tokens of the summary that has replaced the context since the last reply (0: size unknown).
    # Claude Code writes one by itself shortly before the cache of a large context expires.
    handoff: int | None = None


NO_CACHE = Cache()  # nothing known


def cache_after(events: Iterable[Json], known: Cache) -> Cache:
    """*known*, brought up to date with newer *events* (any order): a reply of the main agent
    renews the cache, for the lifetime that its usage names; a compaction is a handoff, until the
    next reply."""
    for ev in sorted(events, key=seq):
        p = ev.get("payload") or {}
        if p.get("type") == "system" and p.get("subtype") == "compact_boundary":
            meta = p.get("compact_metadata") or {}
            known = replace(known, handoff=int(meta.get("post_tokens") or 0))
        elif p.get("type") == "assistant" and not p.get("parent_tool_use_id"):
            usage = (p.get("message") or {}).get("usage") or {}
            written = usage.get("cache_creation") or {}
            if not (usage.get("cache_read_input_tokens")
                    or usage.get("cache_creation_input_tokens")):
                continue  # written by Claude Code itself, or a model that reports no cache
            short = (written.get("ephemeral_5m_input_tokens")
                     and not written.get("ephemeral_1h_input_tokens"))
            at = _instant(ev.get("created_at") or "")
            life = timedelta(minutes=5) if short else timedelta(hours=1)
            known = Cache("" if at.year == 1 else (at + life).isoformat())
    return known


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
    harness: str = "claude"  # what runs the session: claude, codex, agentknit
    confirmed: bool = True  # False: listed by the last start's census, not yet by this one's
    context_used: int = 0  # tokens
    context_max: int = 0  # tokens; 0 when unknown
    security: str = ""  # security level (`security_level`), NO_SANDBOX included; "" when unknown
    cache: Cache = NO_CACHE  # empty while a turn runs, and when unknown

    @property
    def sandboxed(self) -> bool:
        """Known to run in a sandbox."""
        return self.security not in ("", NO_SANDBOX)

    @property
    def where(self) -> str:
        """`hazelbranch@willow`: account and host, each left out when unknown."""
        return "@".join(x for x in (self.account, self.host) if x)

    @property
    def state(self) -> str:
        if not self.confirmed:
            return UNCONFIRMED
        if self.worker_status == "requires_action":
            return NEEDS_YOU
        if self.worker_status == "running":
            return "⚙️"
        return BUCKETS.get(self.bucket, UNKNOWN_BUCKET)

    @property
    def stopped(self) -> bool:
        """Not archived and no Claude Code process connected to claude.ai (one may still run:
        `_diagnose` asks its host)."""
        return not self.connected and not self.archived


def security_level(x: Json) -> str:
    """The security level in a census card's `x-fleet`. A sandbox around the whole session has the
    level it was started at (nono: `secure`), else its name; the harness's own, around its commands
    only, is named with its policy (`codex workspace-write`). "" when the census does not know."""
    if x.get("sandbox_activated") is False:
        return NO_SANDBOX
    if not x.get("sandbox_activated"):
        return ""
    kind, profile = x.get("sandbox_type") or "sandbox", x.get("sandbox_profile") or ""
    return str(profile if kind == "nono" and profile else f"{kind} {profile}".rstrip())


def never_used(d: Json) -> bool:
    """Nobody wrote to the session yet: no turn, and an empty context. The API files it as
    review_ready, but it waits on nothing. Harness Remote opens such sessions ahead of time."""
    meta = d.get("external_metadata") or {}
    return (d.get("status_bucket") in MAY_ASK and not meta.get("turn")
            and not meta.get("post_turn_summary")
            and (meta.get("context_usage") or {}).get("used_tokens") == 0)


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
        bucket="new" if never_used(d) else str(d.get("status_bucket") or ""),
        summary=pts.get("needs_action") or pts.get("status_detail") or "",
        last_event_at=d.get("last_event_at") or d.get("updated_at") or "",
        context_pct=pct,
        created_at=d.get("created_at") or "",
        account=d.get("x_account") or "",
        host=d.get("x_host") or "",
        turn_ended_at=turn_ended_at(d),
        model=meta.get("model") or (d.get("config") or {}).get("model") or "",
        context_used=int(usage.get("used_tokens") or 0),
        context_max=int(usage.get("max_tokens") or 0),
        security=d.get("x_security") or "",
    )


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
    session in a `MAY_ASK` bucket whose id is in *asking* (see `asks_you`) counts as blocked."""
    rows = [session_row(d) for d in raw if d.get("environment_kind") == "bridge"]
    rows = [replace(r, bucket="blocked") if r.bucket in MAY_ASK and r.id in asking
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


def by_activity(rows: Iterable[SessionRow]) -> list[SessionRow]:
    """The rows of every harness in one order, the latest activity first. A Remote Control session
    counts from the end of its last turn: an idle one that reconnects has new events. One whose
    activity is not known is placed by its start."""
    return sorted(rows, reverse=True, key=lambda r: _instant(
        r.turn_ended_at or r.last_event_at or r.created_at))


# --- transcript ---------------------------------------------------------------

@dataclass(frozen=True)
class Entry:
    """One transcript item. kind ∈ you | peer | prompt | assistant | thinking | tool |
    result | error | task | permission | turn."""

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
            elif b.get("type") == "thinking" and (b.get("thinking") or "").strip():
                # a progress note or a summary; most blocks hold only the encrypted signature
                out.append(Entry("thinking", b["thinking"].strip()))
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
