"""Claude quota per account: how full the 5-hour and weekly windows are, and when each resets.

Reads the OAuth usage endpoint that Claude Code's `/usage` shows. The colors, number and
duration formats are copied from genmonkit (`../tokenmaxxing`), and the request from the
`claude-genmon.py` panel built on it, so the two show the same figures.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import httpx
from ccremote import ApiError, Credentials
from rich.text import Text

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLIENT_VERSION = "2.1.142"
GREEN, YELLOW, RED, GREY = "#50c850", "#dcb428", "#dc3c3c", "#aaaaaa"


@dataclass(frozen=True)
class Window:
    pct: float | None = None  # 0..100 used
    resets_at: datetime | None = None


@dataclass(frozen=True)
class Quota:
    five_hour: Window = Window()
    weekly: Window = Window()
    error: str = ""  # why the last read failed; the windows are then those of the read before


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


def _window(raw: Any) -> Window:
    raw = raw or {}  # null when the account has no such window
    pct, at = raw.get("utilization"), raw.get("resets_at")
    return Window(None if pct is None else float(pct), datetime.fromisoformat(at) if at else None)


def fetch(http: httpx.Client, creds: Credentials) -> Quota:
    r = http.get(USAGE_URL, timeout=10, headers={
        "Authorization": f"Bearer {creds.access_token}",
        "Content-Type": "application/json",
        "User-Agent": f"claude-code/{CLIENT_VERSION}",
        "anthropic-client-name": "claude-code",
        "anthropic-client-version": CLIENT_VERSION,
    })
    if not r.is_success:
        try:
            body = r.json()
        except ValueError:
            body = r.text
        raise ApiError("GET", USAGE_URL, r.status_code, body)
    d = r.json()
    return Quota(_window(d.get("five_hour")), _window(d.get("seven_day")))


def failed(previous: Quota | None, error: str) -> Quota:
    """The figures last read are kept, marked as stale by *error*."""
    return replace(previous or Quota(), error=error)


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
