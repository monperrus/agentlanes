"""What is particular to this machine, from `~/.config/agentlanes/config.toml` (or under
`$XDG_CONFIG_HOME`). Everything in it is optional:

    [acp]
    url = "https://harness.example.org"  # the Harness Remote daemon whose agents are listed

    [bridge]
    hosts = ["laptop"]  # hosts that accept no ssh from this one: reached through agent-bridge
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any

PATH = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "agentlanes" / "config.toml"


def _section(name: str) -> dict[str, Any] | None:
    """The table *name*, None when there is none. Raises ValueError when the file is wrong."""
    try:
        found = tomllib.loads(PATH.read_text()).get(name)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as err:
        raise ValueError(f"{PATH}: {err}") from err
    if found is not None and not isinstance(found, dict):
        raise ValueError(f"{PATH}: {name} is not a table")
    return found


def acp_url() -> str:
    """The Harness Remote daemon; "" for none."""
    url = (_section("acp") or {}).get("url", "")
    if not isinstance(url, str):
        raise ValueError(f"{PATH}: acp.url is not a string")  # noqa: TRY004
    return url


def bridged_hosts() -> list[str] | None:
    """The hosts this one reaches only through agent-bridge; None when the file does not say."""
    section = _section("bridge")
    if section is None:
        return None
    hosts = section.get("hosts", [])
    if not isinstance(hosts, list) or not all(isinstance(h, str) for h in hosts):
        raise ValueError(f"{PATH}: bridge.hosts is not a list of names")
    return hosts
