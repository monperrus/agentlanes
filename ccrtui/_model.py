"""Pure views over the Remote Control API data: session rows and transcript entries.

No I/O here, so every rendering rule is unit-testable from canned JSON.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

Json = dict[str, Any]

# status_bucket → (emoji, sort rank); lower rank = needs you sooner
BUCKETS: dict[str, tuple[str, int]] = {
    "blocked": ("❓", 0),
    "review_ready": ("👀", 1),
    "in_progress": ("⚙️", 2),
    "completed": ("✅", 3),
}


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

    @property
    def state(self) -> str:
        if self.worker_status == "requires_action":
            return "✋"
        if self.worker_status == "running":
            return "⚙️"
        return BUCKETS.get(self.bucket, ("·", 9))[0]

    @property
    def dot(self) -> str:
        if self.archived:
            return "📦"
        return "🟢" if self.connected else "⚪"

    @property
    def rank(self) -> int:
        if self.worker_status == "requires_action":
            return -1
        return BUCKETS.get(self.bucket, ("", 9))[1]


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
    )


def select_sessions(raw: list[Json], show_archived: bool = False) -> list[SessionRow]:
    """Remote Control sessions (environment_kind bridge), the ones needing you first,
    then most recent first."""
    rows = [session_row(d) for d in raw if d.get("environment_kind") == "bridge"]
    rows = [r for r in rows if r.archived == show_archived]
    rows.sort(key=lambda r: r.last_event_at, reverse=True)
    if not show_archived:
        rows.sort(key=lambda r: r.rank)
    return rows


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


def _user(payload: Json, source: str) -> list[Entry]:
    content = payload.get("message", {}).get("content")
    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result"
                                         for b in content):
        out = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                text = _text_of(b.get("content"))
                out.append(Entry("error" if b.get("is_error") else "result", _clip(text)))
        return out
    text = _text_of(content)
    if not text.strip():
        return []
    m = _XSESSION.search(text)
    if m:
        return [Entry("peer", m.group(2), who=m.group(1))]
    if source == "client":
        return [Entry("you", text, who=payload.get("client_platform", ""))]
    return [Entry("prompt", text)]


def render_event(ev: Json) -> list[Entry]:
    """Transcript entries for one GET …/events item; [] for protocol noise."""
    p = ev.get("payload") or {}
    t = p.get("type")
    source = ev.get("source", "")
    if t == "user":
        return _user(p, source)
    if t == "assistant":
        out = []
        for b in p.get("message", {}).get("content") or []:
            if b.get("type") == "text" and b.get("text", "").strip():
                out.append(Entry("assistant", b["text"]))
            elif b.get("type") == "tool_use":
                out.append(Entry("tool", _clip(tool_summary(b.get("input") or {})),
                                 who=b.get("name", "")))
        return out
    if t == "result":
        return [Entry("turn", p.get("subtype", ""))]
    if t == "system" and p.get("subtype") == "task_started" and not p.get("ambient"):
        return [Entry("task", p.get("description", ""), who="started")]
    if t == "control_request" and source == "worker":
        req = p.get("request") or {}
        if req.get("subtype") == "can_use_tool":
            return [Entry("permission", _clip(tool_summary(req.get("input") or {})),
                          who=req.get("tool_name", ""))]
    if (t == "control_request" and source == "client"
            and (p.get("request") or {}).get("subtype") == "interrupt"):
        return [Entry("you", "⏹ interrupt", who="")]
    return []


def seq(ev: Json) -> int:
    return int(ev.get("sequence_num") or 0)
