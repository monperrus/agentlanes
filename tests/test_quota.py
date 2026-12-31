"""Quota of the accounts, at the bottom of the left pane."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from ccremote import ApiError, Credentials
from ccremote.testing import FakeServer
from textual.widgets import DataTable, Static

from agentlanes import Quota, _quota
from agentlanes._accounts import Account
from ccrtui import RemoteSessions
from ccrtui import _quota as q

NOW = datetime(2026, 12, 25, 10, 0, tzinfo=UTC)


def usage(p5: float | None, weekly: float | None, now: datetime = NOW) -> dict[str, Any]:
    return {"five_hour": {"utilization": p5, "resets_at": (now + timedelta(
                hours=2, minutes=30, seconds=30)).isoformat()},
            "seven_day": {"utilization": weekly, "resets_at": (now + timedelta(
                days=1, hours=4, seconds=30)).isoformat()}}


def fetch(answer: httpx.Response) -> Quota:
    http = httpx.Client(transport=httpx.MockTransport(lambda _: answer))
    return _quota.fetch(http, Credentials("tok", None))


def styles(quota: Quota) -> set[str]:
    return {str(s.style) for s in q.render([("", quota)], NOW).spans}


@pytest.mark.parametrize(("pct", "expected"), [
    (0, q.GREEN), (49.9, q.GREEN), (50, q.YELLOW), (79.9, q.YELLOW), (80, q.RED), (None, q.GREY)])
def test_color(pct: float | None, expected: str) -> None:
    assert q.color(pct) == expected


@pytest.mark.parametrize(("secs", "expected"), [
    (-5, "0m"), (2400, "40m"), (7200, "2h"), (9000, "2h30m"), (86400, "1d"), (100800, "1d4h")])
def test_format_duration(secs: int, expected: str) -> None:
    assert q.format_duration(secs) == expected


def test_a_line_per_account_with_the_time_left() -> None:
    quota = fetch(httpx.Response(200, json=usage(37, 80)))
    assert q.render([("robert", quota), ("bo", quota)], NOW).plain.splitlines() == [
        "📊 robert  5h  37% 2h30m   week  80% 1d4h",
        "📊 bo      5h  37% 2h30m   week  80% 1d4h"]
    assert {q.GREEN, q.RED} <= styles(quota)


def test_a_missing_window_and_a_passed_reset_are_unknown() -> None:
    quota = fetch(httpx.Response(200, json={"five_hour": None, "seven_day": {
        "utilization": 90, "resets_at": "2026-12-25T10:00:00Z"}}))
    assert q.render([("", quota)], NOW).plain.split() == ["📊", "5h", "?", "week", "?"]


def test_a_failed_read_keeps_the_figures_in_grey_and_says_why_without_any() -> None:
    old = _quota.failed(fetch(httpx.Response(200, json=usage(37, 80))), "429")
    assert "37%" in (text := q.render([("", old)], NOW).plain) and "old" in text
    assert not {q.GREEN, q.RED} & styles(old)
    assert q.render([("bo", _quota.failed(None, "429"))], NOW).plain == "📊 bo  ❌ 429"
    with pytest.raises(ApiError, match="429"):
        fetch(httpx.Response(429, text="slow down"))


async def test_the_left_pane_ends_with_each_accounts_quota() -> None:
    server = FakeServer()
    server.add_session("alpha", connection_status="connected")
    tokens: list[str] = []

    def handle(req: httpx.Request) -> httpx.Response:
        if str(req.url) != _quota.USAGE_URL:
            return server.handle(req)
        tokens.append(req.headers["authorization"])
        return httpx.Response(200, json=usage(
            37 if tokens[-1] == "Bearer A" else 91, 80, datetime.now(UTC)))

    def account(uuid: str, label: str, token: str) -> Account:
        return Account(uuid, label, "h", "/d", lambda: Credentials(token, None))

    app = RemoteSessions(httpx.Client(transport=httpx.MockTransport(handle)),
                         lambda: Credentials("A", None), interval=0.2, accounts=lambda _: [
                             account("a", "robert", "A"), account("b", "hazelbranch", "B")])
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one("#quota", Static)
        for _ in range(100):
            if "91%" in str(panel.render()) and panel.region.height == 2:
                break
            await asyncio.sleep(0.05)
        await pilot.pause()
        first, second = str(panel.render()).splitlines()
        assert "robert " in first and "37% 2h30m" in first
        assert "hazelbranch" in second and "91%" in second
        table, lacks = app.query_one("#sessions", DataTable), app.query_one("#lacks", Static)
        right = app.query_one("#right")
        assert table.region.bottom == lacks.region.y and lacks.region.bottom == panel.region.y
        assert panel.region.bottom == right.region.bottom
        assert panel.region.right <= right.region.x, "not under the transcript"
        assert len(tokens) <= 3, "not read at every poll of the list"
