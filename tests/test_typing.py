"""Nothing that comes in by itself disturbs who types in the message box."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from ccremote.testing import FakeServer
from textual.events import AppBlur, AppFocus
from textual.pilot import Pilot
from textual.widgets._toast import Toast

from ccrtui import RemoteSessions
from ccrtui._app import MessageBox

from .test_app import make, until


@asynccontextmanager
async def typing(server: FakeServer) -> AsyncIterator[
        tuple[RemoteSessions, Pilot[None], MessageBox, str, str]]:
    """The app with "hello" typed to the first of two sessions."""
    a, b = (server.add_session(title, connection_status="connected",
                               last_event_at=f"2026-12-07T{hour}:00:00Z")
            for title, hour in (("alpha", 11), ("beta", 10)))
    app = make(server)
    async with app.run_test(size=(100, 30), notifications=True) as pilot:
        await until(pilot, lambda: app.current == a and len(app.rows) == 2)
        await pilot.pause(0.3)  # the list has its width
        await pilot.press("m", *"hello")
        yield app, pilot, app.query_one("#msg", MessageBox), a, b


@pytest.mark.parametrize("away", [False, True])
@pytest.mark.parametrize("how", ["gone", "disconnected"])
async def test_the_session_and_the_text_stay_when_the_session_goes(how: str, away: bool) -> None:
    server = FakeServer()
    async with typing(server) as (app, pilot, box, a, b):
        if away:  # another window has the focus meanwhile
            app.post_message(AppBlur())
            await until(pilot, lambda: app.focused is None)
        if how == "gone":
            del server.sessions[a]
        else:
            server.sessions[a].extra["connection_status"] = "disconnected"
        await until(pilot, lambda: [r.id for r in app.agents.rows()] == [b])
        await asyncio.sleep(0.5)  # polls go on
        if away:
            app.post_message(AppFocus())
        await until(pilot, lambda: app.focused is box)
        await pilot.press("!")
        assert (app.current, box.text) == (a, "hello!")
        await pilot.press("escape")
        await until(pilot, lambda: app.current == b and [r.id for r in app.rows] == [b])
        assert box.text == ""


async def test_a_popup_covers_the_list_not_the_message_box() -> None:
    async with typing(FakeServer()) as (app, pilot, box, _, _):
        app._fail(RuntimeError("HTTP 503 " + "no upstream " * 10))
        await until(pilot, lambda: any(t.region.area for t in app.screen.query(Toast)))
        await pilot.pause(0.2)
        toast = app.screen.query_one(Toast)
        assert toast.region.area and not toast.region.overlaps(app.query_one("#right").region)
        assert app.focused is box and box.text == "hello"
        await pilot.press("escape")
        await until(pilot, lambda: toast.region.right > app.query_one("#right").region.x)


async def test_the_message_box_keeps_its_place_when_the_list_and_the_meter_grow() -> None:
    server = FakeServer()
    async with typing(server) as (app, pilot, box, a, b):
        before = box.region
        server.sessions[b].title = "a much longer title than before it was"
        server.sessions[a].extra["external_metadata"] = {"model": "claude-" + "long-" * 20}
        await until(pilot, lambda: any(r.title.startswith("a much") for r in app.rows))
        await pilot.pause(0.5)
        assert box.region == before
        await pilot.press("escape")
        await until(pilot, lambda: box.region.x > before.x and box.region.y < before.y)


async def test_the_box_holds_its_place_when_focused_before_the_list_is_there() -> None:
    server = FakeServer()
    app = make(server)
    async with app.run_test(size=(100, 30), notifications=True) as pilot:
        await pilot.press("m")
        assert app.current is None and not app.screen.has_class("typing")
        s = server.add_session("alpha", connection_status="connected")
        await until(pilot, lambda: app.current == s and app.screen.has_class("typing"))
        await pilot.pause(0.3)
        box = app.query_one("#msg", MessageBox)
        before = box.region
        assert app.query_one("#left").region.width >= len("alpha")
        server.sessions[s].title = "a much longer title than before it was"
        await until(pilot, lambda: app.rows[0].title.startswith("a much"))
        await pilot.pause(0.3)
        assert box.region == before and app.focused is box


async def test_leaving_a_session_does_not_take_the_focus_from_who_types_on() -> None:
    async with typing(FakeServer()) as (app, pilot, box, a, _):
        app._left(a, "it has exited")
        await pilot.pause(0.3)
        assert app.focused is box and app.current == a and box.text == "hello"


async def test_what_is_typed_follows_the_session_to_remote_control() -> None:
    async with typing(FakeServer()) as (app, pilot, box, a, b):
        app._attached(a, b)
        await until(pilot, lambda: app.current == b)
        assert app.focused is box and box.text == "hello"
