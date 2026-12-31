"""ccremote-tui command line.

Keys: ↑/↓ pick a session · m or Tab: type a message, Enter sends, Ctrl+J new line · Tab, Shift+Tab or Esc: back to the list
      y allow or answer a permission prompt · n deny it · s start an archived session again · i interrupt · e rename · x end its process and archive/restore · a show archived (disconnected sessions go there by themselves) · o open on claude.ai · c put a session that has only its tmux pane on Remote Control
      Ctrl+G copies the text selected with the mouse · r refresh · q quit
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import httpx

from agentlanes import HUMAN_PLATFORMS, Fleet, acp_url, discover, from_file, have_census, lanes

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
    p.add_argument("--platform", default="web_claude_ai", choices=HUMAN_PLATFORMS,
                   help="client platform announced when sending; Claude Code treats the "
                        "text as typed by you in that app (default web_claude_ai)")
    p.add_argument("--send-via", choices=("tmux", "api"),
                   help="tmux (default where there is a fleet census): type your messages into the tmux pane running the "
                        "session, found by the fleet census (~/bin/agents.py), over ssh; "
                        "api (default elsewhere): post them on the phone's lane; runs no census, so "
                        "only sessions on Remote Control and ACP agents are listed")
    p.add_argument("--acp", metavar="URL",
                   help="Harness Remote daemon whose ACP agents are listed too, its password in "
                        "the keyring (remote-agent login); empty for none (default: acp.url in "
                        "~/.config/agentlanes/config.toml)")
    return p


def send_via(asked: str | None) -> str:
    """The lane of the messages to Claude Code: typing needs the census, which knows the panes."""
    return asked or ("tmux" if have_census() else "api")


def main(argv: list[str] | None = None) -> int:
    a = parser().parse_args(argv)
    creds = from_file(a.credentials)
    try:
        acp = acp_url() if a.acp is None else a.acp
    except ValueError as err:
        print(f"❌ {err}", file=sys.stderr)
        return 1
    try:
        creds()
    except (OSError, KeyError, ValueError) as err:
        print(f"❌ no claude.ai login usable: {err!r}", file=sys.stderr)
        return 1
    with httpx.Client(timeout=20) as http:
        fleet = Fleet()
        panes = fleet.census if send_via(a.send_via) == "tmux" else None
        accounts = None if a.credentials else (
            lambda known: discover(fleet.hosts, fleet.run, fleet.here, known))
        RemoteSessions(http, creds, a.interval, a.history, a.platform, panes=panes,
                       restarter=fleet, accounts=accounts,
                       lanes=lanes(fleet.run, fleet.here, acp)).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
