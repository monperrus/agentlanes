"""agentlanes: list the agents of the fleet and reach each over its lane, whatever harness runs
it. Claude Code sessions go over claude.ai (Remote Control) or their tmux pane, Codex and
agentknit ones over what those harnesses speak (PROTOCOL.md). `Agents` is the entry point.
No user interface here: `ccrtui` is one, built on this."""

from __future__ import annotations

from ccremote import CredentialsSource, from_file
from ccremote._api import HUMAN_PLATFORMS

from ._accounts import Account, discover
from ._agents import (
    API_FAILURES,
    FAILURES,
    Agents,
    Asked,
    Listing,
    NotSent,
    NotStarted,
    Sent,
    explain,
)
from ._diagnose import Diagnosis
from ._lanes import Lane, lanes
from ._model import (
    Entry,
    Json,
    Permission,
    SessionRow,
    allow,
    answer_for,
    deny,
    render_event,
    seq,
    track_permission,
)
from ._quota import Quota, Window
from ._restart import Fleet, Origin
from ._terminate import NotTerminated
from ._tmux import Pane, type_into
from ._unattached import Unattached, View

__all__ = [
    "API_FAILURES", "FAILURES", "HUMAN_PLATFORMS", "Account", "Agents", "Asked",
    "CredentialsSource", "Diagnosis", "Entry", "Fleet", "Json", "Lane", "Listing", "NotSent",
    "NotStarted", "NotTerminated", "Origin", "Pane", "Permission", "Quota", "Sent", "SessionRow",
    "Unattached", "View", "Window", "allow", "answer_for", "deny", "discover", "explain",
    "from_file", "lanes", "render_event", "seq", "track_permission", "type_into",
]
