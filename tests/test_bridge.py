"""A host reached only through agent-bridge: a stand-in for `agent-bridge.py request`, no ssh."""

from __future__ import annotations

import hashlib
import json
import socket
import sys
from pathlib import Path
from typing import Any

import pytest
from ccremote import Credentials
from ccremote.testing import OAUTH, TRUSTED, FakeServer

from agentlanes import _bridge, _lanes, _tmux
from agentlanes._hosts import on_host, why
from agentlanes._restart import Fleet
from agentlanes._unattached import View, from_cards, look
from ccrtui import RemoteSessions
from ccrtui._app import MessageBox

from .test_app import log_text, until

HERE = socket.gethostname().split(".")[0]
# The host behind the bridge. Never this machine's own name: the bridge's near end (its
# `rendezvous`) is never among the hosts it bridges, and a test that named this host as the
# far one would have `on_host` run locally here (it failed on ash, 2026-12-28).
FAR = "ash" if HERE != "ash" else "cedar"
TOOL = """
import json, sys
from pathlib import Path
d = Path(sys.argv[0]).parent
op = json.load(sys.stdin)
with open(d / "asked", "a") as f:
    f.write(json.dumps({"host": sys.argv[2], **op}) + "\\n")
said = json.loads((d / ("typed" if "text" in op else "read" if op["op"] == "read" else "seen")).read_text())
if "exit" in said:
    print("agent-bridge request: " + said["why"], file=sys.stderr)
    sys.exit(said["exit"])
print(json.dumps(said))
"""
VIEW = {"alive": True, "screen": "❯ hello", "dialog": "", "status": "idle", "bridge": "", "updated": 0}
CARD = {"name": "far", "supportedInterfaces": [{"url": f"tmux://{FAR}/v:0.0?pane=%2594&socket=%2Fs"}],
        "x-fleet": {"harness": "claude", "host": FAR, "pid": 42, "session": "f5186",
                    "started_at": "2026-12-28T06:00:00+0100"}}
TARGET = {"host": FAR, "pid": 42, "session": "f5186", "pane": "%94", "socket": "/s"}


class Bridge:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.say("seen", VIEW)
        self.say("typed", {"typed": True, "closed": ""})

    def say(self, name: str, said: dict[str, Any]) -> None:
        (self.tmp / name).write_text(json.dumps(said))

    @property
    def asked(self) -> list[dict[str, Any]]:
        f = self.tmp / "asked"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


@pytest.fixture
def bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bridge:
    (tmp_path / "tool.py").write_text(TOOL)
    monkeypatch.setattr(_bridge, "REQUEST", [sys.executable, str(tmp_path / "tool.py"), "request"])
    _bridge.FLEET.write_text(json.dumps({"agent_bridge": {"rendezvous": HERE, "hosts": [FAR]}}))
    return Bridge(tmp_path)


def fleet_of(tmp: Path) -> Fleet:
    def run(argv: list[str]) -> str:
        raise AssertionError(f"ran {argv}")
    return Fleet(cards=lambda: [CARD], state=tmp / "o.json", run=run, here=HERE)


def test_only_the_bridges_hosts_seen_from_its_near_end(bridge: Bridge) -> None:
    assert _bridge.bridged(FAR, HERE) and _bridge.bridged(FAR, HERE + ".example.org")
    assert not _bridge.bridged("willow", HERE) and not _bridge.bridged(FAR, "willow")
    _bridge.FLEET.unlink()
    assert not _bridge.bridged(FAR, HERE)


def test_look_key_and_text_go_through_the_bridge(bridge: Bridge, tmp_path: Path) -> None:
    u, fleet = from_cards([CARD])[f"pane-{FAR}-42"], fleet_of(tmp_path)
    assert look(fleet, u) == View(**VIEW)  # type: ignore[arg-type]
    bridge.say("seen", {**VIEW, "pressed": False})
    assert look(fleet, u, View(True, dialog="1. Yes"), "1").pressed is False
    bridge.say("typed", {"typed": True, "closed": "Cost $1"})
    assert _tmux.type_into(u.pane, "/cost") == "Cost $1"
    assert bridge.asked == [
        {**TARGET, "op": "look"},
        {**TARGET, "op": "type", "key": "1", "dialog": hashlib.sha1(b"1. Yes").hexdigest()},
        {**TARGET, "op": "type", "text": "/cost"}]


def test_an_unreadable_answer_is_not_a_refusal(bridge: Bridge) -> None:
    (bridge.tmp / "typed").write_text("[1]")
    with pytest.raises(_bridge.NoAnswer):
        _bridge.request(FAR, {"op": "type", "text": "x"})


def test_nothing_else_is_tried_on_such_a_host(bridge: Bridge) -> None:
    argv = on_host(FAR, "touch /tmp/x", HERE)
    assert argv[0] == "sh" and "touch" not in argv[-1]
    from agentlanes._hosts import _run
    with pytest.raises(Exception, match="255") as err:
        _run(argv)
    assert why(err.value) == f"{FAR} is not reachable from {HERE}, only its panes are"
    assert on_host("willow", "true", HERE)[0] == "ssh"


@pytest.mark.parametrize(("code", "told", "said"), [
    (1, f"{FAR} is not connected", f"❌ not sent: tmux {FAR} %94: {FAR} is not connected"),
    (3, f"no answer from {FAR}", f"❔ not known if sent: no answer from {FAR}. It may have")])
async def test_the_screen_shows_and_a_failed_send_gives_the_text_back(
        bridge: Bridge, tmp_path: Path, code: int, told: str, said: str) -> None:
    fleet = fleet_of(tmp_path)
    app = RemoteSessions(FakeServer().client(), lambda: Credentials(OAUTH, TRUSTED), interval=0.2,
                         panes=fleet.census, restarter=fleet)
    async with app.run_test(size=(140, 40), notifications=True) as pilot:
        await until(pilot, lambda: app.current == f"pane-{FAR}-42" and "❯ hello" in log_text(app))
        bridge.say("typed", {"exit": code, "why": told})
        await pilot.press("m", *"hi", "enter")
        await until(pilot, lambda: any(n.message.startswith(said) for n in app._notifications))
        assert app.query_one("#msg", MessageBox).text == "hi"
        bridge.say("typed", {"typed": True, "closed": ""})
        await pilot.press("enter")
        await until(pilot, lambda: app.query_one("#msg", MessageBox).text == "")
        await until(pilot, lambda: [a.get("text") for a in bridge.asked if "text" in a] == ["hi", "hi"])


def test_a_lane_session_behind_the_bridge_is_read_through_it(bridge: Bridge) -> None:
    def run(argv: list[str]) -> str:
        raise AssertionError(f"ran {argv}")
    lane = _lanes.AgentknitLane(run, HERE)
    lane.feed([{"name": "far", "supportedInterfaces": [{"url": f"agentknit-control://{FAR}/m//s/3762_control.sock"}],
                "x-fleet": {"host": FAR, "session": "3762", "read": [
                    {"means": "agentknit-journal", "address": "/s/3762_journal.jsonl"}]}}])
    tail = "".join(json.dumps(r) + "\n" for r in (
        {"type": "message", "msg": {"role": "assistant", "content": "Need from you:\n- Q1.1: go?"}},
        {"type": "turn_end"}))
    bridge.say("read", {"at": 1000.25, "tail": tail})
    seen = _lanes.look([lane], {})
    assert seen == {"agentknit-3762": _lanes.Seen("1970-01-01T00:16:40.250000+00:00", "requires_action", 1000.25)}
    assert [e.kind for e in lane.read("agentknit-3762").entries] == ["assistant", "turn"]
    for said in ({"at": 1000.25}, {"at": 0}, {"exit": 1, "why": "not connected"}, {"exit": 3, "why": "?"}):
        bridge.say("read", said)
        assert _lanes.look([lane], seen) == seen
    op = {"host": FAR, "op": "read", "harness": "agentknit", "session": "3762"}
    assert bridge.asked[:3] == [{**op, "since": 0}, {**op, "since": 0}, {**op, "since": 1000.25}]
