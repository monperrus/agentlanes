"""How the list and the line under the message box write ages, sizes and hosts."""

from __future__ import annotations

from datetime import UTC, datetime

from agentlanes import Cache, SessionRow


def tokens(n: int) -> str:
    """`950`, `89k`, `1M`, `1.2M`."""
    if n < 1000:
        return str(n)
    return f"{n / 1000:.0f}k" if n < 999_500 else f"{round(n / 1e6, 1):g}M"


def cache_left(c: Cache, now: datetime | None = None) -> float | None:
    """Seconds until the prompt cache expires, negative once it has; None when unknown."""
    try:
        return (datetime.fromisoformat(c.until) - (now or datetime.now(UTC))).total_seconds()
    except ValueError:
        return None


def cache_icon(c: Cache, now: datetime | None = None) -> str:
    """📝 handed off, 🧊 expired without a handoff; "" when still cached or unknown."""
    left = cache_left(c, now)
    return "📝" if c.handoff is not None else "🧊" if left is not None and left <= 0 else ""


def cache_state(r: SessionRow, now: datetime | None = None) -> str:
    """What the next message finds: `🔥 cached 42m`, `🧊 not cached, rewrites 238k`,
    `📝 handed off, 20k summary`; "" when unknown."""
    icon, left = cache_icon(r.cache, now), cache_left(r.cache, now)
    if icon == "📝":
        return "📝 handed off" + (f", {tokens(r.cache.handoff)} summary" if r.cache.handoff else "")
    if icon == "🧊":
        return "🧊 not cached" + (f", rewrites {tokens(r.context_used)}" if r.context_used else "")
    return f"🔥 cached {int(left // 60)}m" if left is not None else ""


def footer(r: SessionRow, lane: str = "", now: datetime | None = None) -> str:
    """The line under the message box: host, model, context size, cache, lane, security level.
    What is unknown is left out."""
    parts = []
    if r.host:
        parts.append(f"💻 {r.host}")
    if r.model:
        parts.append(f"🧠 {r.model.removeprefix('claude-')}")
    if r.context_max:
        parts.append(f"ctx {tokens(r.context_used)}/{tokens(r.context_max)} ({r.context_pct}%)")
    if cache := cache_state(r, now):
        parts.append(cache)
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
