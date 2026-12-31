"""`Agents` over every lane there is. A new lane is added here."""

from __future__ import annotations

from collections.abc import Callable, Iterable

import httpx
from ccremote import CredentialsSource

from . import _acp, _config, _restart, _tmux
from ._accounts import Account
from ._agents import Agents
from ._base import Lane
from ._claude import ClaudeLane
from ._hosts import Run
from ._lanes import AgentknitLane, CodexLane
from ._pane import PaneLane, Typer


def lanes(run: Run, here: str, acp: str | None = None) -> list[Lane]:
    """The lanes besides the two to Claude Code. *acp*: the Harness Remote daemon; "" for none, by
    default the one of the configuration file."""
    acp = _config.acp_url() if acp is None else acp
    return [CodexLane(run, here), AgentknitLane(run, here),
            *([_acp.AcpLane(acp, state=_restart.STATE.with_name("acp-left.json"))] if acp else [])]


def connect(http: httpx.Client, creds: CredentialsSource, *, fleet: _restart.Fleet | None = None,
            panes: Callable[[], dict[str, _tmux.Pane]] | None = None,
            typer: Typer = _tmux.type_into, platform: str = "web_claude_ai",
            accounts: Callable[[list[Account]], list[Account]] | None = None, history: int = 100,
            others: Iterable[Lane] | None = None) -> Agents:
    """The two Claude lanes, then *others*: by default those of `lanes`, when *fleet*
    can reach the hosts. Messages to a Remote Control session are typed into its pane when *panes*
    is given (`Fleet.census`), else they go over the API."""
    if others is None:
        others = lanes(fleet.run, fleet.here) if fleet is not None else []
    return Agents([
        ClaudeLane(http, creds, fleet=fleet, platform=platform, types=panes is not None, typer=typer,
                   accounts=accounts, history=history),
        PaneLane(fleet, typer), *others], fleet, panes)
