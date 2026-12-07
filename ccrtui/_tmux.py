"""Type a message into the tmux pane that runs a Remote Control session's Claude Code.

The fleet census (`agents.py list --scope operator --json`) publishes one A2A card per
agent; a Remote Control agent's card lists both `claude-remote-control://session_<id>`
and `tmux://<host>/<target>?pane=%N&socket=<path>`. That pair maps a `cse_<id>` session
to its pane. The text is typed as keystrokes, then Enter, over ssh unless the pane is on
this host: Claude Code takes it as typed in its terminal, not as a paste.
"""

from __future__ import annotations

import json
import shlex
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

AGENTS = [str(Path.home() / "bin" / "agents.py"), "list", "--scope", "operator", "--json"]
RC_SCHEME = "claude-remote-control://session_"
PARTIAL = 3  # agents.py exit status when some cards had errors; the JSON is complete
CHUNK = 100 # characters per burst of keys; a 4000-character burst reads as a paste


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


def cards(cmd: list[str] = AGENTS, timeout: float = 180) -> list[dict[str, Any]]:
    """The fleet census's agent cards; raises OSError / CalledProcessError / ValueError.
    Exit 3 is a census with errors (a host down, a card without channel): its cards are good."""
    r = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout)
    if r.returncode not in (0, PARTIAL):
        raise subprocess.CalledProcessError(r.returncode, cmd, r.stdout, r.stderr)
    data = json.loads(r.stdout)
    return data if isinstance(data, list) else data.get("agents", [])


def census(cmd: list[str] = AGENTS, timeout: float = 180) -> dict[str, Pane]:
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
    if pane.host == here:
        return ["sh", "-c", script]
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", pane.host, script]


def type_into(pane: Pane, text: str) -> None:
    """Raises OSError / CalledProcessError / TimeoutExpired when the text did not get there."""
    subprocess.run(type_argv(pane, text, socket.gethostname()), stdin=subprocess.DEVNULL,
                   capture_output=True, text=True, check=True, timeout=120)
