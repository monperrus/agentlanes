"""`Agents` over every lane there is. A new lane is added here."""

from __future__ import annotations

from collections.abc import Callable, Iterable

import httpx
from ccremote import CredentialsSource

from . import _restart, _tmux
from ._accounts import Account
from ._agents import Agents
from ._base import Lane
from ._claude import ClaudeLane
from ._lanes import lanes
from ._pane import PaneLane, Typer


def connect(http: httpx.Client, creds: CredentialsSource, *, fleet: _restart.Fleet | None = None,
            panes: Callable[[], dict[str, _tmux.Pane]] | None = None,
            typer: Typer = _tmux.type_into, platform: str = "web_claude_ai",
            accounts: Callable[[list[Account]], list[Account]] | None = None, history: int = 100,
            others: Iterable[Lane] | None = None) -> Agents:
    """The two Claude lanes, then *others*: by default those to every other harness, when *fleet*
    can reach the hosts. Messages to a Remote Control session are typed into its pane when *panes*
    is given (`Fleet.census`), else they go over the API."""
    if others is None:
        others = lanes(fleet.run, fleet.here) if fleet is not None else []
    return Agents([
        ClaudeLane(http, creds, fleet=fleet, platform=platform, types=panes is not None, typer=typer,
                   accounts=accounts, history=history),
        PaneLane(fleet, typer), *others], fleet, panes)
