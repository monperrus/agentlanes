"""Live sessions that are not on Remote Control: claude.ai does not know them, so the list
would miss them, among them a session that waits on a permission prompt and cannot be
attached for that very reason. The fleet census finds them; their tmux pane is what a client
shows of them, and where it types.

LOOK runs with python3 on the host (over ssh unless it is this one). It prints the screen
and the open dialog, and presses a key only if the dialog is still the one you saw.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from . import _bridge, _hosts, _tmux
from ._model import SessionRow, security_level

PREFIX = "pane-"  # row id: pane-<host>-<pid>, where a Remote Control session has cse_…
CHOICE = re.compile(r"^\W*(\d)\. +(\S.*)$", re.MULTILINE)  # `❯ 1. Yes`

# python3 -c LOOK <pid> <local session id> <pane> <tmux socket> [<digest> <key>]
LOOK = r'''
import glob, hashlib, json, os, re, subprocess, sys, time
pid, session, pane, socket = sys.argv[1:5]

def tmux(*args):
    base = ["tmux"] + (["-S", socket] if socket else [])
    return subprocess.run(base + list(args), capture_output=True, text=True, timeout=10,
                          check=True).stdout

def stat(p):
    return open("/proc/" + p + "/stat").read().rsplit(")", 1)[1].split()

def record():
    # pid is Claude Code's own process, or the launcher that started it: the census gives the
    # outermost one, while the record is under Claude Code's
    for f in glob.glob(os.path.expanduser("~") + "/.claude*/sessions/[0-9]*.json"):
        try:
            d = json.load(open(f))
            p = os.path.basename(f)[:-5]
            if d.get("sessionId") != session or str(d.get("procStart")) != stat(p)[19]:
                continue
            while p != pid and int(p) > 1:
                p = stat(p)[1]
        except (OSError, ValueError):
            continue
        if p == pid:
            return d

def look():
    screen = [l.rstrip() for l in tmux("capture-pane", "-p", "-t", pane).splitlines()]
    while screen and not screen[-1]:
        screen.pop()
    parts = [[]]  # what stands between the full-width rules
    for l in screen:
        if re.match(r"\s*\u2500{8}", l):
            parts.append([])
        else:
            parts[-1].append(l)
    dialog = ""
    for p in parts:
        text = "\n".join(p)
        if re.search(r"esc to (cancel|close|go back|exit)|enter to confirm", text, re.I) \
                and re.search(r"^\W*1\. ", text, re.M):
            dialog = text
    # one without numbers, as "Trust this folder?": its keys are the last line of the screen.
    # Enter there picks the option marked, "No, exit" for that one
    if not dialog and screen and re.search(
            r"esc to (cancel|close|go back|exit)|enter to confirm", screen[-1], re.I):
        dialog = "\n".join(parts[-1])
    return "\n".join(screen), dialog

d = record()
out = {"alive": d is not None}
if d:
    screen, dialog = look()
    if len(sys.argv) > 5:
        same = hashlib.sha1(dialog.encode()).hexdigest() == sys.argv[5]
        out["pressed"] = same
        if same:
            tmux("send-keys", "-t", pane, sys.argv[6])
            time.sleep(1)
            screen, dialog = look()
            d = record() or d
    out.update(screen=screen, dialog=dialog, status=d.get("status") or "",
               bridge=d.get("bridgeSessionId") or "", updated=d.get("updatedAt") or 0)
print(json.dumps(out))
'''


@dataclass(frozen=True)
class Unattached:
    id: str
    title: str
    cwd: str
    pid: int
    session: str
    pane: _tmux.Pane
    started_at: str
    security: str = ""  # as `SessionRow.security`


@dataclass(frozen=True)
class View:
    """What its host said of a session."""
    alive: bool
    screen: str = ""
    dialog: str = ""
    status: str = ""
    bridge: str = ""
    updated: float = 0  # epoch ms
    pressed: bool = True

    @property
    def gone(self) -> bool:
        """Not to be listed: it ended, or is on Remote Control now (claude.ai lists it)."""
        return not self.alive or bool(self.bridge)

    @property
    def choices(self) -> dict[str, str]:
        """The open dialog's numbered options: {"1": "Yes", …}."""
        return dict(CHOICE.findall(self.dialog))


def from_cards(cards: list[dict[str, Any]]) -> dict[str, Unattached]:
    """The Claude Code sessions of a census that have a tmux pane but no Remote Control."""
    out = {}
    for c in cards:
        x = c.get("x-fleet") or {}
        urls = [i.get("url", "") for i in c.get("supportedInterfaces") or []]
        pane = _tmux.pane_of_card(c)
        if x.get("harness") != "claude" or pane is None or not x.get("pid") \
                or not x.get("session") or any(u.startswith(_tmux.RC_SCHEME) for u in urls):
            continue
        sid = f"{PREFIX}{pane.host}-{x['pid']}"
        out[sid] = Unattached(sid, c.get("name") or sid, x.get("cwd") or "", int(x["pid"]),
                              x["session"], pane, x.get("started_at") or "", security_level(x))
    return out


def look(fleet: _hosts.Reach, u: Unattached, seen: View | None = None, key: str = "") -> View:
    """Ask the host for the pane's screen; with *key*, press it first if the pane still
    shows the dialog of *seen*. Raises OSError, SubprocessError or ValueError."""
    digest = hashlib.sha1((seen.dialog if seen else "").encode()).hexdigest()
    if _bridge.bridged(u.pane.host, fleet.here):
        op = _tmux.bridge_op(u.pane, "type", key=key, dialog=digest) if key \
            else _tmux.bridge_op(u.pane, "look")
        return View(**_bridge.request(u.pane.host, op))
    args = [str(u.pid), u.session, u.pane.pane, u.pane.socket]
    if key:
        args += [digest, key]
    said = json.loads(fleet.run(_hosts.on_host(
        u.pane.host, shlex.join(["python3", "-c", LOOK, *args]), fleet.here)))
    return View(**said)


def row(u: Unattached, v: View | None) -> SessionRow:
    updated = datetime.fromtimestamp(v.updated / 1000, UTC).isoformat() if v and v.updated else ""
    return SessionRow(
        id=u.id, title=u.title, connected=True, archived=False,
        worker_status="" if v is None else "requires_action" if v.dialog
        else "running" if v.status == "busy" else "idle",
        bucket="completed" if v else "", summary="not on Remote Control: this is its tmux pane",
        last_event_at=updated, context_pct=None, created_at=u.started_at, host=u.pane.host,
        security=u.security)
