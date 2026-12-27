"""ccremote-tui command line.

Keys: ↑/↓ pick a session · m or Tab: type a message, Enter sends, Ctrl+J new line · Tab, Shift+Tab or Esc: back to the list
      y allow or answer a permission prompt · n deny it · s start an archived session again · i interrupt · e rename · x end its process and archive/restore · a show archived (disconnected sessions go there by themselves) · o open on claude.ai
      Ctrl+G or Ctrl+C copy the text selected with the mouse · r refresh · q quit
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import httpx
from ccremote import _api, from_file

from . import _accounts, _lanes, _restart
from ._app import RemoteSessions


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ccremote-tui", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--interval", type=float, default=5.0, help="poll period in seconds")
    p.add_argument("--history", type=int, default=100,
                   help="events per page read when a session is opened; older pages "
                        "follow while fewer than 10 transcript entries show")
    p.add_argument("--credentials", type=Path,
                   help="only the account of this Claude Code credentials file; default: "
                        "every account Claude Code is logged in as, in ~/.claude* here and "
                        "on the fleet hosts (~/.claude/.credentials.json, or "
                        "$CCREMOTE_CREDENTIALS, until they are found)")
    p.add_argument("--platform", default="web_claude_ai", choices=_api.HUMAN_PLATFORMS,
                   help="client platform announced when sending; Claude Code treats the "
                        "text as typed by you in that app (default web_claude_ai)")
    p.add_argument("--send-via", choices=("tmux", "api"), default="tmux",
                   help="tmux (default): type your messages into the tmux pane running the "
                        "session, found by the fleet census (~/bin/agents.py), over ssh; "
                        "api: post them on the phone's lane")
    return p


def main(argv: list[str] | None = None) -> int:
    a = parser().parse_args(argv)
    creds = from_file(a.credentials)
    try:
        creds()
    except (OSError, KeyError, ValueError) as err:
        print(f"❌ no claude.ai login usable: {err!r}", file=sys.stderr)
        return 1
    with httpx.Client(timeout=20) as http:
        fleet = _restart.Fleet()
        panes = fleet.census if a.send_via == "tmux" else None
        accounts = None if a.credentials else (
            lambda known: _accounts.discover(fleet.hosts, fleet.run, fleet.here, known))
        RemoteSessions(http, creds, a.interval, a.history, a.platform, panes=panes,
                       restarter=fleet, accounts=accounts,
                       lanes=_lanes.lanes(fleet.cards, fleet.run, fleet.here)).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
