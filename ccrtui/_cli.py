"""ccremote-tui command line.

Keys: ↑/↓ pick a session · m or Tab: type a message, Enter sends, Ctrl+J new line · Tab, Shift+Tab or Esc: back to the list
      i interrupt · e rename · x archive/restore · a show archived · o open on claude.ai
      r refresh · q quit
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import httpx
from ccremote import from_file

from ._app import RemoteSessions


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ccremote-tui", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--interval", type=float, default=5.0, help="poll period in seconds")
    p.add_argument("--history", type=int, default=100,
                   help="events loaded when a session is opened")
    p.add_argument("--credentials", type=Path,
                   help="Claude Code credentials file (default ~/.claude/.credentials.json, "
                        "or $CCREMOTE_CREDENTIALS)")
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
        RemoteSessions(http, creds, a.interval, a.history).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
