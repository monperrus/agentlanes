"""Type a message into the tmux pane that runs a Remote Control session's Claude Code.

The fleet census (`agents.py list --scope operator --json`) publishes one A2A card per
agent; a Remote Control agent's card lists both `claude-remote-control://session_<id>`
and `tmux://<host>/<target>?pane=%N&socket=<path>`. That pair maps a `cse_<id>` session
to its pane. The text is pasted as one bracketed paste, then Enter, over ssh unless the
pane is on this host: Claude Code takes it as typed in its terminal.
"""

from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

AGENTS = [str(Path.home() / "bin" / "agents.py"), "list", "--scope", "operator", "--json"]
RC_SCHEME = "claude-remote-control://session_"


@dataclass(frozen=True)
class Pane:
    host: str
    pane: str  # tmux pane id, `%93`
    socket: str = ""  # tmux server socket; "" = the default one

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


def panes_from_cards(cards: list[dict[str, Any]]) -> dict[str, Pane]:
    """`cse_<id>` → Pane, for every card that has both a Remote Control and a tmux interface."""
    out: dict[str, Pane] = {}
    for c in cards:
        urls = [i.get("url", "") for i in c.get("supportedInterfaces") or []]
        rc = next((u for u in urls if u.startswith(RC_SCHEME)), None)
        pane = next((p for u in urls if (p := pane_of(u))), None)
        if rc and pane:
            out["cse_" + rc.removeprefix(RC_SCHEME)] = pane
    return out


def census(cmd: list[str] = AGENTS, timeout: float = 180) -> dict[str, Pane]:
    """Run the fleet census; raises OSError / CalledProcessError / ValueError on failure."""
    out = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=timeout).stdout
    data = json.loads(out)
    return panes_from_cards(data if isinstance(data, list) else data.get("agents", []))


def type_argv(pane: Pane, here: str) -> list[str]:
    """Command that reads the text on stdin and types it into *pane*, then Enter."""
    t = ["tmux", *(["-S", pane.socket] if pane.socket else [])]
    buf = f"ccrtui-{os.getpid()}"
    script = " && ".join(shlex.join(c) for c in (
        [*t, "load-buffer", "-b", buf, "-"],
        [*t, "paste-buffer", "-p", "-d", "-b", buf, "-t", pane.pane],
        ["sleep", "0.3"],  # else Enter can land inside the paste
        [*t, "send-keys", "-t", pane.pane, "Enter"],
    ))
    if pane.host == here:
        return ["sh", "-c", script]
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", pane.host, script]


def type_into(pane: Pane, text: str) -> None:
    """Raises OSError / CalledProcessError / TimeoutExpired when the text did not get there."""
    subprocess.run(type_argv(pane, socket.gethostname()), input=text, text=True,
                   capture_output=True, check=True, timeout=30)
