"""Running a command on a host of the fleet, over ssh unless it is this one."""

from __future__ import annotations

import shlex
import subprocess
from collections.abc import Callable
from typing import Protocol

from . import _bridge, _ssh

SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ClearAllForwardings=yes"]
Run = Callable[[list[str]], str]  # argv → stdout; raises OSError / SubprocessError


class Reach(Protocol):
    """What reaches the hosts: a `_restart.Fleet`."""

    @property
    def here(self) -> str: ...
    @property
    def run(self) -> Run: ...


def on_host(host: str, script: str, here: str) -> list[str]:
    """The command that runs *script* on *host*. For a host behind the bridge, which has no such
    operation, one that says so and fails as an ssh that did not get through."""
    if host == here:
        return ["sh", "-c", script]
    if _bridge.bridged(host, here):
        said = f"{host} is not reachable from {here}, only its panes are"
        return ["sh", "-c", f"echo {shlex.quote(said)} >&2; exit 255"]
    return [*SSH, _ssh.target(host), script]


def why(err: Exception) -> str:
    """What went wrong, for a person: a failed command's stderr, never the command itself
    (str(err) quotes all of it, the script sent to the host included)."""
    if isinstance(err, subprocess.CalledProcessError):
        return (err.stderr or "").strip() or f"exit {err.returncode}"
    if isinstance(err, subprocess.TimeoutExpired):
        return f"timed out after {err.timeout:g} s"
    return str(err) or type(err).__name__


def _run(argv: list[str]) -> str:
    return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          check=True, timeout=120).stdout
