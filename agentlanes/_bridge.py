"""Look at and type into the panes of a host that this one cannot ssh into, and read its Codex and
agentknit transcripts, through agent-fleet's agent-bridge: `~/bin/agent-bridge.py request HOST` signs
one operation, and that host runs it on the live session's pane, or the transcript, it names. Only
those three operations exist: everything else done on a host (starting, ending or diagnosing
a session, reading its logins) is not possible there.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from . import _config

FLEET = Path.home() / "bin" / "fleet.json"
REQUEST = [str(Path.home() / "bin" / "agent-bridge.py"), "request"]
NO_ANSWER = 3  # its exit status when the operation was sent and no answer came
TIMEOUT = 90.0  # longer than the bridge itself waits for an answer


class NoAnswer(OSError):
    """The operation was sent and no answer came: it may have been done."""


def bridged(host: str, here: str) -> bool:
    """Whether *host* is reached only through the bridge, whose near end is this host: as the
    configuration file says (`_config`), else agent-fleet's."""
    if (hosts := _config.bridged_hosts()) is not None:
        return host in hosts and host != here
    try:
        cfg = json.loads(FLEET.read_text()).get("agent_bridge") or {}
    except (OSError, ValueError, AttributeError):
        return False
    return host in cfg.get("hosts", []) and cfg.get("rendezvous") == here.split(".")[0]


def request(host: str, op: dict[str, Any]) -> dict[str, Any]:
    """Run *op* on *host*. Raises NoAnswer, or another OSError when it was not done."""
    try:
        r = subprocess.run([*REQUEST, host], input=json.dumps(op), capture_output=True, text=True,
                           check=False, timeout=TIMEOUT)
    except subprocess.TimeoutExpired as err:
        raise NoAnswer(f"no answer from {host}") from err
    if r.returncode:
        why = r.stderr.strip().removeprefix("agent-bridge request: ") or f"exit {r.returncode}"
        raise NoAnswer(why) if r.returncode == NO_ANSWER else OSError(why)
    try:
        return dict(json.loads(r.stdout))
    except (ValueError, TypeError) as err:
        raise NoAnswer(f"unreadable answer from {host}: {r.stdout.strip()[:200]}") from err
