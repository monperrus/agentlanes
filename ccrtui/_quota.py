"""The accounts' quotas as lines under the session list. The colors, number and duration
formats are copied from genmonkit (`../tokenmaxxing`), as in the `claude-genmon.py` panel."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from rich.text import Text

from agentlanes import Quota, Window

GREEN, YELLOW, RED, GREY = "#50c850", "#dcb428", "#dc3c3c", "#aaaaaa"


def color(pct: float | None, warn: float = 50, crit: float = 80) -> str:
    """Traffic-light color for a 0..100 utilization percentage."""
    if pct is None:
        return GREY
    return GREEN if pct < warn else YELLOW if pct < crit else RED


def fmt_pct(pct: float | None) -> str:
    return "?" if pct is None else f"{max(0.0, min(100.0, pct)):.0f}%"


def format_duration(total_secs: int) -> str:
    """`40m`, `2h30m`, `1d4h`."""
    hours, remainder = divmod(max(0, total_secs), 3600)
    minutes = remainder // 60
    if hours >= 24:
        days, hours = divmod(hours, 24)
        return f"{days}d{hours}h" if hours else f"{days}d"
    if hours:
        return f"{hours}h{minutes}m" if minutes else f"{hours}h"
    return f"{minutes}m"


def render(quotas: Sequence[tuple[str, Quota]], now: datetime | None = None) -> Text:
    """One line per (account label, quota): `label  5h 37% 2h30m  week 80% 1d4h`, the
    durations being the time left until the reset. Grey = stale."""
    now = now or datetime.now(UTC)
    width = max((len(label) for label, _ in quotas), default=0)
    lines = []
    for label, q in quotas:
        line = Text("📊 ")
        if width:
            line.append(f"{label:<{width}}  ")
        if q.error and q.five_hour == q.weekly == Window():
            line.append(f"❌ {q.error}"[:40], style=RED)
            lines.append(line)
            continue
        for name, w in (("5h", q.five_hour), ("week", q.weekly)):
            passed = w.resets_at is not None and w.resets_at <= now
            pct = None if passed else w.pct  # used up before that reset: no longer true
            left = ("" if w.resets_at is None or passed
                    else format_duration(int((w.resets_at - now).total_seconds())))
            line.append(f"{name} ", style="dim")
            line.append(f"{fmt_pct(pct):>4}", style=GREY if q.error else color(pct))
            line.append(f" {left:<6}" + ("  " if name == "5h" else ""), style="dim")
        if q.error:
            line.append(" ⚠️ old", style=GREY)
        line.rstrip()
        lines.append(line)
    return Text("\n").join(lines)
