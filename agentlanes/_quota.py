"""Claude quota per account: how full the 5-hour and weekly windows are, and when each resets.

Reads the OAuth usage endpoint that Claude Code's `/usage` shows. The request is copied from
the `claude-genmon.py` panel, so the two show the same figures.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

import httpx
from ccremote import ApiError, Credentials

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLIENT_VERSION = "2.1.142"


@dataclass(frozen=True)
class Window:
    pct: float | None = None  # 0..100 used
    resets_at: datetime | None = None


@dataclass(frozen=True)
class Quota:
    five_hour: Window = Window()
    weekly: Window = Window()
    error: str = ""  # why the last read failed; the windows are then those of the read before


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
