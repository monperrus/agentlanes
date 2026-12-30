"""How the list and the line under the message box write ages, sizes and hosts."""

from __future__ import annotations

from datetime import UTC, datetime

from agentlanes import SessionRow


def tokens(n: int) -> str:
    """`950`, `89k`, `1M`, `1.2M`."""
    if n < 1000:
        return str(n)
    return f"{n / 1000:.0f}k" if n < 999_500 else f"{round(n / 1e6, 1):g}M"


def footer(r: SessionRow, lane: str = "") -> str:
    """The line under the message box: host, model, context size, lane, security level. What
    is unknown is left out."""
    parts = []
    if r.host:
        parts.append(f"💻 {r.host}")
    if r.model:
        parts.append(f"🧠 {r.model.removeprefix('claude-')}")
    if r.context_max:
        parts.append(f"ctx {tokens(r.context_used)}/{tokens(r.context_max)} ({r.context_pct}%)")
    if lane:
        parts.append(f"🔌 {lane}")
    if r.security:
        parts.append(f"{'🔒' if r.sandboxed else '🔓'} {r.security}")
    return " · ".join(parts)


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
