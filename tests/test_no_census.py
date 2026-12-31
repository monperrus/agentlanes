"""Without the fleet census (`~/bin/agents.py`): Claude Code sessions on Remote Control work, and
a line below the list says what is missing. With one: it says while the list is not complete."""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path

import pytest
from ccremote import Credentials
from ccremote.testing import OAUTH, TRUSTED, FakeServer
from textual.widgets import Static

from agentlanes import Fleet, NoCensus, _tmux, have_census, lanes
from agentlanes._restart import Origin
from ccrtui import _cli
from ccrtui._app import RemoteSessions

from .test_app import until
from .test_lanes import AK_CARD, CODEX_CARD, Host


@pytest.fixture
def no_agents_py(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "agents.py"
    monkeypatch.setattr(_tmux, "AGENTS", [str(path), "list"])
    return path


def app_with(server: FakeServer, fleet: Fleet, census: bool = True) -> RemoteSessions:
    return RemoteSessions(server.client(), lambda: Credentials(OAUTH, TRUSTED), interval=60,
                          panes=fleet.census if census else None, restarter=fleet,
                          lanes=lanes(fleet.run, fleet.here, acp=""))


def below(app: RemoteSessions) -> str:
    """The line below the list as the screen draws it; "" when it takes no place there."""
    line = app.query_one("#lacks", Static)
    return " ".join(line.render_line(y).text.strip() for y in range(line.size.height)).strip()


def test_a_missing_census_says_where_it_is_looked_for(no_agents_py: Path, tmp_path: Path) -> None:
    assert not have_census()
    with pytest.raises(NoCensus, match="no fleet census: .*agents.py"):
        Fleet(state=tmp_path / "origins.json").census()
    no_agents_py.write_text("#!/bin/sh\necho '[]'\n")
    no_agents_py.chmod(0o755)
    assert have_census()
    assert Fleet(state=tmp_path / "origins.json").census() == {}


def test_messages_go_over_the_api_without_a_census(no_agents_py: Path) -> None:
    assert _cli.send_via(None) == "api"
    assert _cli.send_via("tmux") == "tmux"  # asked for: not replaced
    no_agents_py.write_text("")
    assert _cli.send_via(None) == "tmux"
    assert _cli.send_via("api") == "api"


def test_a_session_of_this_host_is_found_without_a_census(no_agents_py: Path,
                                                         tmp_path: Path) -> None:
    fleet = Fleet(state=tmp_path / "origins.json", run=lambda argv: "f11e\t/home/m/r\t\n",
                  here="ash")
    assert fleet.locate("cse_01") == Origin("ash", "/home/m/r", "f11e")


async def test_a_claude_session_is_listed_and_written_to_without_a_census(
        no_agents_py: Path, tmp_path: Path) -> None:
    server = FakeServer()
    sid = server.add_session("alpha", connection_status="connected")
    fleet = Fleet(state=tmp_path / "origins.json", run=Host({}), here="ash")
    app = app_with(server, fleet, census=False)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: app.current == sid)
        await until(pilot, lambda: "no fleet census" in below(app))
        await pilot.press("m", *"hello", "enter")
        await until(pilot, lambda: any(e["event_type"] == "user"
                                       for e in server.sessions[sid].inbound))


async def test_a_line_says_so_until_a_census_is_done(tmp_path: Path) -> None:
    done = threading.Event()

    def slow() -> list[dict[str, object]]:
        assert done.wait(20)
        return [CODEX_CARD, AK_CARD]
    server = FakeServer()
    server.add_session("alpha", connection_status="connected")
    fleet = Fleet(cards=slow, state=tmp_path / "origins.json", run=Host({}), here="ash")
    app = app_with(server, fleet)
    async with app.run_test(size=(120, 40)) as pilot:
        try:
            await until(pilot, lambda: len(app.rows) == 1
                        and "waiting for the fleet census" in below(app))
        finally:
            done.set()
        await until(pilot, lambda: len(app.rows) == 3 and below(app) == "")


async def test_a_line_says_so_when_the_last_census_failed(tmp_path: Path) -> None:
    fails = [True]

    def cards() -> list[dict[str, object]]:
        if fails[0]:
            raise subprocess.CalledProcessError(1, ["agents.py"], "", "boom")
        return [CODEX_CARD]
    server = FakeServer()
    server.add_session("alpha", connection_status="connected")
    fleet = Fleet(cards=cards, state=tmp_path / "origins.json", run=Host({}), here="ash")
    app = app_with(server, fleet)
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: "the last fleet census failed" in below(app))
        fails[0] = False
        app.refresh_panes()
        await until(pilot, lambda: len(app.rows) == 2 and below(app) == "")


def test_the_card_of_the_documentation_is_understood(no_agents_py: Path, tmp_path: Path) -> None:
    """PROTOCOL.md's example, printed by a census program of one's own."""
    text = (Path(__file__).parent.parent / "PROTOCOL.md").read_text()
    example = text.split("```json\n")[1].split("```")[0]
    no_agents_py.write_text(f"#!/bin/sh\ncat <<'EOF'\n{example}EOF\nexit 3\n")
    no_agents_py.chmod(0o755)
    fleet = Fleet(state=tmp_path / "origins.json")
    assert fleet.census() == {"cse_01Example": _tmux.Pane("ash", "%1")}
    assert fleet.hosts == {"ash"}
    assert fleet.origins["cse_01Example"].cwd == "/home/robert/watch"
