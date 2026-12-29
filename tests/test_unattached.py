"""Sessions not on Remote Control: found in the census, shown and answered in their pane."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from ccremote import Credentials
from ccremote.testing import OAUTH, TRUSTED, FakeServer
from textual.widgets import Static

from agentlanes._restart import Fleet
from agentlanes._tmux import Pane
from agentlanes._unattached import Unattached, View, from_cards, look, row
from ccrtui import RemoteSessions
from ccrtui._app import MessageBox

from .test_app import log_text, until

RULE = "─" * 60
ASKS = "Do you want to proceed?\n ❯ 1. Yes\n   2. Yes, and switch to auto mode\n   3. No\n Esc to cancel"


def card(pid: int = 42, rc: bool = False, harness: str = "claude", tmux: bool = True) -> dict[str, Any]:
    urls = ["tmux://willow/v:0.0?pane=%2594&socket=%2Ftmp%2Fs"] if tmux else []
    urls += ["claude-remote-control://session_016xA"] if rc else []
    return {"name": "tinydiamond", "supportedInterfaces": [{"url": u} for u in urls],
            "x-fleet": {"harness": harness, "host": "willow", "pid": pid, "session": "f5186",
                        "cwd": "/r", "started_at": "2026-11-16T18:49:29+0100"}}


def test_only_claude_sessions_with_a_pane_and_no_remote_control() -> None:
    assert from_cards([card(1, rc=True), card(2, harness="codex"), card(3, tmux=False)]) == {}
    u = from_cards([card()])["pane-willow-42"]
    assert (u.title, u.session, u.pane) == ("tinydiamond", "f5186", Pane("willow", "%94", "/tmp/s"))


def test_row_state_and_options() -> None:
    u = from_cards([card()])["pane-willow-42"]
    asks = View(True, ASKS, ASKS, "waiting")
    assert asks.choices == {"1": "Yes", "2": "Yes, and switch to auto mode", "3": "No"}
    assert [row(u, v).state for v in (asks, View(True, status="busy"), View(True, status="idle"), None)
            ] == ["❓", "⚙️", "✅", "❔"]
    assert not row(u, asks).stopped and row(u, asks).host == "willow"


# --- the script, on a real tmux server of its own ------------------------------------

@pytest.fixture
def pane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Unattached, Fleet]]:
    """A pane showing a permission prompt, whose process echoes the key it gets."""
    if shutil.which("tmux") is None:
        pytest.skip("no tmux")
    sock = str(tmp_path / "s")
    (tmp_path / "ask.sh").write_text(
        f"printf '%s\\n' 'npm publish 1. not an option' '{RULE}' '{ASKS}'; "
        "IFS= read -rsn1 k; clear; printf 'got %q\\n' \"$k\"; sleep 60")
    subprocess.run(["tmux", "-S", sock, "-f", "/dev/null", "new-session", "-d", "-x", "80", "-y", "20",
                    f"bash {tmp_path}/ask.sh"], check=True, env={**os.environ, "LC_ALL": "C.UTF-8"})
    time.sleep(0.5)
    monkeypatch.setenv("HOME", str(tmp_path))
    pid = os.getpid()
    start = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
    d = tmp_path / ".claude" / "sessions"
    d.mkdir(parents=True)
    (d / f"{pid}.json").write_text(json.dumps({"pid": pid, "procStart": start, "sessionId": "f5186",
                                               "status": "waiting", "updatedAt": 1797800000000}))
    yield (Unattached("pane-here-1", "t", "/r", pid, "f5186", Pane("here", "%0", sock), ""),
           Fleet(cards=list, state=tmp_path / "o.json", here="here"))
    subprocess.run(["tmux", "-S", sock, "kill-server"], check=False)


def test_look_reads_the_dialog_and_presses_a_key_in_it(pane: tuple[Unattached, Fleet]) -> None:
    u, fleet = pane
    seen = look(fleet, u)
    assert seen.alive and seen.status == "waiting" and not seen.gone
    assert "npm publish" in seen.screen and "npm publish" not in seen.dialog
    assert list(seen.choices) == ["1", "2", "3"]
    after = look(fleet, u, seen, "2")
    assert after.pressed and "got 2" in after.screen and after.dialog == ""


def test_look_presses_nothing_when_the_dialog_is_another(pane: tuple[Unattached, Fleet]) -> None:
    u, fleet = pane
    after = look(fleet, u, View(True, "", "Delete everything?\n 1. Yes\n esc to cancel"), "1")
    assert not after.pressed and "got" not in after.screen and after.dialog


def test_a_session_is_found_by_the_pid_of_its_launcher(pane: tuple[Unattached, Fleet]) -> None:
    """The census gives the outermost process, Claude Code's record is under its own pid."""
    u, fleet = pane
    assert look(fleet, Unattached(**{**u.__dict__, "pid": os.getppid()})).alive
    child = subprocess.Popen(["sleep", "30"])
    try:
        assert look(fleet, Unattached(**{**u.__dict__, "pid": child.pid})).gone, "not above it"
    finally:
        child.kill()


def test_look_at_another_session_says_it_is_gone(pane: tuple[Unattached, Fleet]) -> None:
    u, fleet = pane
    assert look(fleet, Unattached(**{**u.__dict__, "session": "other"})).gone


# --- the app --------------------------------------------------------------------------

class Host(Fleet):
    """A census with one unattached session, whose pane shows *view*; keys pressed are kept."""

    def __init__(self, tmp: Path, view: dict[str, Any]) -> None:
        super().__init__(cards=lambda: [card()], state=tmp / "o.json", run=self._answer, here="ash")
        self.view, self.keys = view, []  # type: ignore[var-annotated]

    def _answer(self, argv: list[str]) -> str:
        assert argv[0] == "ssh" and "willow" in argv
        import shlex
        if len(args := shlex.split(argv[-1])[3:]) > 4:
            self.keys.append(args[5])
        return json.dumps({"alive": True, "screen": "", "dialog": "", "status": "idle", **self.view})


def app_of(server: FakeServer, fleet: Host, typed: list[tuple[Pane, str]]) -> RemoteSessions:
    return RemoteSessions(server.client(), lambda: Credentials(OAUTH, TRUSTED), interval=0.2,
                          panes=fleet.census, restarter=fleet,
                          typer=lambda pane, text: typed.append((pane, text)))


async def test_a_session_stuck_on_a_prompt_is_listed_first_and_answered(tmp_path: Path) -> None:
    server, typed = FakeServer(), []  # type: ignore[var-annotated]
    s = server.add_session("attached", connection_status="connected")
    fleet = Host(tmp_path, {"screen": f"lake build          │\n{RULE}\n{ASKS}", "dialog": ASKS, "status": "waiting"})
    app = app_of(server, fleet, typed)
    async with app.run_test(size=(140, 40)) as pilot:
        await until(pilot, lambda: [r.id for r in app.rows] == ["pane-willow-42", s])
        app.query_one("#sessions").focus()
        await pilot.press("home", "up")
        await until(pilot, lambda: app.current == "pane-willow-42" and "lake build" in log_text(app))
        await until(pilot, lambda: app.rows[0].state == "❓")
        assert "│" not in log_text(app)
        assert "3. No" in str(app.query_one("#pending", Static).render())
        await pilot.press("y")
        await until(pilot, lambda: fleet.keys == ["1"])
        await pilot.press("n")
        await until(pilot, lambda: fleet.keys == ["1", "Escape"])
        await pilot.press("m", "2", "enter")
        await until(pilot, lambda: fleet.keys == ["1", "Escape", "2"])
        await pilot.press("9", "enter")
        await until(pilot, lambda: any("not sent" in str(n.message) for n in app._notifications))
        await pilot.press("escape", "x")
        await until(pilot, lambda: any("not on Remote Control" in str(n.message)
                                       for n in app._notifications))
        assert typed == [] and len(fleet.keys) == 3, "no text ever goes into a dialog"


async def test_a_message_goes_to_its_pane_and_the_row_leaves_once_attached(tmp_path: Path) -> None:
    server, typed = FakeServer(), []  # type: ignore[var-annotated]
    fleet = Host(tmp_path, {"screen": "❯"})
    app = app_of(server, fleet, typed)
    async with app.run_test(size=(140, 40)) as pilot:
        await until(pilot, lambda: app.current == "pane-willow-42" and bool(app.agents.views))
        await pilot.press("m", *"/remote-control", "enter")
        await until(pilot, lambda: typed == [(Pane("willow", "%94", "/tmp/s"), "/remote-control")])
        fleet.view = {"screen": "❯", "bridge": "session_016xA"}
        await until(pilot, lambda: app.rows == [])


# the script a failed command quotes holds `[tag=…` look-alikes, as LOOK does
FAILED = ["ssh", "-o", "BatchMode=yes", "ash", 'base = ["tmux"] + (["-S", socket])']


@pytest.mark.parametrize(("err", "why"), [
    (subprocess.CalledProcessError(255, FAILED, "", "ssh: Could not resolve hostname [/x]\n"),
     "ssh: Could not resolve hostname [/x]"),
    (subprocess.CalledProcessError(255, FAILED, "", ""), "exit 255"),
    (subprocess.TimeoutExpired(FAILED, 120), "timed out after 120 s"),
])
async def test_a_host_that_fails_gives_the_message_back_and_says_why(
        tmp_path: Path, err: Exception, why: str) -> None:
    server, typed = FakeServer(), []  # type: ignore[var-annotated]
    fleet = Host(tmp_path, {"screen": "❯"})
    app = app_of(server, fleet, typed)
    async with app.run_test(size=(140, 40), notifications=True) as pilot:
        await until(pilot, lambda: app.current == "pane-willow-42" and bool(app.agents.views))

        def fail(argv: list[str]) -> str:
            raise err

        fleet.run = fail
        await pilot.press("m", *"hello", "enter")
        await until(pilot, lambda: any(n.message == f"❌ not sent: willow %94: {why}"
                                       for n in app._notifications))
        await pilot.pause(0.2)  # the popup is drawn
        assert app.query_one("#msg", MessageBox).text == "hello" and typed == []
