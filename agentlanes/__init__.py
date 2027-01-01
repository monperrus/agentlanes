"""agentlanes: list the agents of the fleet and reach each over its lane, whatever harness runs
it. Claude Code sessions go over claude.ai (Remote Control) or their tmux pane, Codex and
agentknit ones over what those harnesses speak (PROTOCOL.md), the agents of a Harness Remote daemon
over its HTTP API. `connect` gives an `Agents`, the entry point.
No user interface here: `ccrtui` is one, built on this."""

from __future__ import annotations

from ccremote import CredentialsSource, from_file
from ccremote._api import HUMAN_PLATFORMS

from ._accounts import Account, discover
from ._acp import AcpLane
from ._agents import Agents
from ._base import (
    API_FAILURES,
    FAILURES,
    Lane,
    NotSent,
    NotStarted,
    Reading,
    Refused,
    Sent,
    explain,
)
from ._claude import ClaudeLane
from ._config import acp_url
from ._connect import connect, lanes
from ._diagnose import Diagnosis
from ._lanes import AgentknitLane, CodexLane, FileLane
from ._model import (
    Cache,
    Entry,
    Json,
    Permission,
    SessionRow,
    allow,
    answer_for,
    deny,
)
from ._pane import PaneLane
from ._quota import Quota, Window
from ._restart import Fleet, Origin
from ._terminate import NotTerminated
from ._tmux import NoCensus, Pane, have_census, type_into
from ._unattached import View

__all__ = [
    "API_FAILURES", "FAILURES", "HUMAN_PLATFORMS", "Account", "AcpLane",
    "AgentknitLane", "Agents", "Cache",
    "ClaudeLane", "CodexLane", "CredentialsSource", "Diagnosis", "Entry", "FileLane", "Fleet",
    "Json", "Lane", "NoCensus", "NotSent", "NotStarted", "NotTerminated", "Origin", "Pane", "PaneLane",
    "Permission", "Quota", "Reading", "Refused", "Sent", "SessionRow", "View", "Window", "acp_url", "allow",
    "answer_for", "connect", "deny", "discover", "explain", "from_file",
    "have_census", "lanes", "type_into",
]
