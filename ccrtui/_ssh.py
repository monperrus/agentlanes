"""The name to give `ssh` for a fleet host.

The census names a host by its hostname (`tmux://hazelbranch/…`), which may not resolve
where the TUI runs: the ssh config may only have an alias with the login (`hazelbranch-robert`,
as sshgraph writes them). Same rule as `ssh_target` of agent-fleet's census.py, so every
host the census reached is reached here too.
"""

from __future__ import annotations

import getpass
from pathlib import Path

CONFIG = Path.home() / ".ssh" / "config"


def _hosts(config: Path) -> set[str]:
    """The literal names of the `Host` lines of an ssh config (patterns skipped)."""
    try:
        lines = config.read_text().splitlines()
    except OSError:
        return set()
    names: set[str] = set()
    for line in lines:
        words = line.split()
        if len(words) > 1 and words[0].lower() == "host":
            names.update(w for w in words[1:] if not any(ch in w for ch in "*?!"))
    return names


def target(host: str, config: Path | None = None, user: str | None = None) -> str:
    """*host* itself when the config names it, else its alias `host-<user>`, else its only
    `host-*` alias, else *host* (DNS). *config* is by default CONFIG, *user* this login."""
    names = _hosts(config or CONFIG)
    if host in names:
        return host
    own = f"{host}-{user or getpass.getuser()}"
    if own in names:
        return own
    aliases = [n for n in names if n.startswith(f"{host}-")]
    return aliases[0] if len(aliases) == 1 else host
