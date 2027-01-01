"""Type a message into the tmux pane that runs a Remote Control session's Claude Code.

The fleet census (`agents.py list --scope operator --json`) publishes one A2A card per
agent; a Remote Control agent's card lists both `claude-remote-control://session_<id>`
and `tmux://<host>/<target>?pane=%N&socket=<path>`. That pair maps a `cse_<id>` session
to its pane. The text is typed as keystrokes, then Enter, over ssh unless the pane is on
this host: Claude Code takes it as typed in its terminal, not as a paste. A slash
command's dialog (`/cost`) is then read off the screen and closed with Escape, except the one
where `/exit` asks whether to stop background work: Escape there means to stay, so Enter
confirms it.
"""

from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import _bridge, _ssh
from ._model import LEAVE

AGENTS = [str(Path.home() / "bin" / "agents.py"), "list", "--scope", "operator", "--json"]
RC_SCHEME = "claude-remote-control://session_"
PARTIAL = 3  # agents.py exit status when some cards had errors; the JSON is complete
CHUNK = 100 # characters per burst of keys; a 4000-character burst reads as a paste
DIALOG_WAIT = 2.0  # seconds after a slash command before reading the pane for a dialog
# The footer of a dialog a slash command opens (`/cost`: "esc to close", `/model`: "esc to
# cancel", `/config`: "esc to go back"); a running turn says "esc to interrupt" instead.
DIALOG_FOOTER = r"esc to (close|cancel|go back|exit)"
# The option marked when `/exit` finds background work (shells, agents) running
EXIT_CONFIRM = "❯ 1. Exit and stop tasks"
EXIT_LINES = 5  # last lines to find it in: the transcript above may quote it


@dataclass(frozen=True)
class Pane:
    host: str
    pane: str  # tmux pane id, `%93`
    socket: str = ""  # tmux server socket; "" = the default one
    # The Claude Code process in it and its local session id: the bridge checks both
    pid: int = field(default=0, compare=False)
    session: str = field(default="", compare=False)

    def __str__(self) -> str:
        return f"{self.host} {self.pane}"


def pane_of(url: str) -> Pane | None:
    """`tmux://host/target?pane=%2593&socket=%2Ftmp%2Ftmux-1008%2Fdefault` → Pane."""
    u = urlsplit(url)
    if u.scheme != "tmux" or not u.hostname:
        return None
    q = parse_qs(u.query)
    pane = (q.get("pane") or [""])[0]
    if not pane:
        return None
    return Pane(u.hostname, pane, (q.get("socket") or [""])[0])


def pane_of_card(card: dict[str, Any]) -> Pane | None:
    """The pane of a census card, with the process and session that run in it."""
    urls = [i.get("url", "") for i in card.get("supportedInterfaces") or []]
    pane = next((p for u in urls if (p := pane_of(u))), None)
    x = card.get("x-fleet") or {}
    return pane and replace(pane, pid=int(x.get("pid") or 0), session=str(x.get("session") or ""))


def bridge_op(pane: Pane, op: str, **more: Any) -> dict[str, Any]:
    """An operation on *pane* as `_bridge.request` takes it."""
    return {"op": op, "pid": pane.pid, "session": pane.session, "pane": pane.pane,
            "socket": pane.socket, **more}


def rc_session(card: dict[str, Any]) -> str:
    """`cse_<id>` of a census card with a Remote Control interface, else ""."""
    urls = [i.get("url", "") for i in card.get("supportedInterfaces") or []]
    rc = next((u for u in urls if u.startswith(RC_SCHEME)), None)
    return "cse_" + rc.removeprefix(RC_SCHEME) if rc else ""


def panes_from_cards(cards: list[dict[str, Any]]) -> dict[str, Pane]:
    """`cse_<id>` → Pane, for every card that has both a Remote Control and a tmux interface."""
    out: dict[str, Pane] = {}
    for c in cards:
        sid, pane = rc_session(c), pane_of_card(c)
        if sid and pane:
            out[sid] = pane
    return out


class NoCensus(FileNotFoundError):
    """This machine has no census program."""


def have_census() -> bool:
    return os.path.isfile(AGENTS[0])


def cards(cmd: list[str] | None = None, timeout: float = 180) -> list[dict[str, Any]]:
    """The fleet census's agent cards; raises OSError (NoCensus without the program) /
    CalledProcessError / ValueError.
    Exit 3 is a census with errors (a host down, a card without channel): its cards are good."""
    if cmd is None:
        if not have_census():
            raise NoCensus(f"no fleet census: {AGENTS[0]} is missing")
        cmd = AGENTS
    r = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout)
    if r.returncode not in (0, PARTIAL):
        raise subprocess.CalledProcessError(r.returncode, cmd, r.stdout, r.stderr)
    data = json.loads(r.stdout)
    return data if isinstance(data, list) else data.get("agents", [])


def census(cmd: list[str] | None = None, timeout: float = 180) -> dict[str, Pane]:
    """Run the fleet census; raises OSError / CalledProcessError / ValueError on failure."""
    return panes_from_cards(cards(cmd, timeout))


def type_argv(pane: Pane, text: str, here: str) -> list[str]:
    """Command that types *text* into *pane* as keystrokes, then Enter.

    Not a paste: Claude Code turns a pasted block (bracketed or not, or one big burst of
    keys) into a `[Pasted text]` placeholder, submitted wrapped in <pasted_content>. So
    each line goes as literal keys in CHUNK-sized bursts, one tmux call each, with Ctrl+J
    (Claude Code's new line) between lines."""
    t = ["tmux", *(["-S", pane.socket] if pane.socket else [])]
    keys: list[list[str]] = []
    for i, line in enumerate(text.replace("\r", "").split("\n")):
        if i:
            keys.append([*t, "send-keys", "-t", pane.pane, "C-j"])
        keys += [[*t, "send-keys", "-t", pane.pane, "-l", "--", line[j:j + CHUNK]]
                 for j in range(0, len(line), CHUNK)]
    keys += [["sleep", "0.3"], [*t, "send-keys", "-t", pane.pane, "Enter"]]
    script = " && ".join(shlex.join(c) for c in keys)
    if text.startswith("/"):
        script += " && " + _close_dialog(t, pane.pane, text.strip() in LEAVE)
    if pane.host == here:
        return ["sh", "-c", script]
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", _ssh.target(pane.host), script]


def _close_dialog(t: list[str], pane: str, leaving: bool) -> str:
    """Shell that, if the pane now shows a dialog (its last line is a DIALOG_FOOTER),
    prints the screen and closes the dialog with Escape: left open, it would take the
    next message's keys. Never Escape otherwise: on a running turn it interrupts.
    *leaving*: the command was to exit, so Enter if the dialog is EXIT_CONFIRM's."""
    cap = shlex.join([*t, "capture-pane", "-p", "-t", pane])
    esc = shlex.join([*t, "send-keys", "-t", pane, "Escape"])
    if leaving:
        enter = shlex.join([*t, "send-keys", "-t", pane, "Enter"])
        esc = (f"if printf '%s\\n' \"$s\" | grep -v '^[[:space:]]*$' | tail -n {EXIT_LINES} | "
               f"grep -qF {shlex.quote(EXIT_CONFIRM)}; then {enter}; else {esc}; fi")
    return (f"sleep {DIALOG_WAIT} && s=$({cap}) && "
            "if printf '%s\\n' \"$s\" | grep -v '^[[:space:]]*$' | tail -n 1 | "
            f"grep -qiE {shlex.quote(DIALOG_FOOTER)}; "
            f"then {esc} && printf '%s\\n' \"$s\"; fi")


def confirms_exit(screen: str) -> bool:
    """Whether *screen* ends with the dialog where `/exit` asks to stop background work."""
    lines = [ln for ln in screen.splitlines() if ln.strip()]
    return any(EXIT_CONFIRM in ln for ln in lines[-EXIT_LINES:])


def type_into(pane: Pane, text: str) -> str:
    """The screen of the dialog a slash command opened and that was closed, else "".
    Raises OSError / CalledProcessError / TimeoutExpired when the text did not get there,
    _bridge.NoAnswer when it is not known."""
    if _bridge.bridged(pane.host, socket.gethostname()):
        said = _bridge.request(pane.host, bridge_op(pane, "type", text=text))
        closed = str(said.get("closed") or "")
        # A bridge without `confirmed` closes every dialog with Escape
        if text.strip() in LEAVE and confirms_exit(closed) and said.get("confirmed") is not True:
            raise OSError("it has background work and asked whether to stop it, which its bridge "
                          "did not confirm: exit it in its terminal")
        return closed
    r = subprocess.run(type_argv(pane, text, socket.gethostname()), stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, check=True, timeout=120)
    return r.stdout
