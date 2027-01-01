"""The lane to Claude Code sessions that are not on Remote Control: their tmux pane is all there
is of them. It is read as a screen, and typed into."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from . import _bridge, _restart, _tmux, _unattached
from ._base import Lane, NotSent, Reading, Refused, Sent
from ._hosts import why
from ._model import LEAVE, Json, SessionRow

ATTACH_WAIT = 20  # seconds /rc has to connect a session; it takes about 2
LOOK_EVERY = 60  # seconds between looks at a pane nobody reads
Typer = Callable[[_tmux.Pane, str], object]


def type_into_pane(typer: Typer, pane: _tmux.Pane, text: str, reading: Reading | None = None) -> str:
    """Type *text* into *pane*; the screen of the dialog that opened, if one did. Raises NotSent."""
    try:
        dialog = typer(pane, text)
    except _bridge.NoAnswer as err:
        raise NotSent(f"{err}. It may have been typed: look at its transcript or screen before "
                      "you send it again", maybe=True, reading=reading) from err
    except (OSError, subprocess.SubprocessError) as err:
        raise NotSent(f"tmux {pane}: {why(err)}", reading=reading) from err
    return dialog if isinstance(dialog, str) else ""


def leaving(text: str, dialog: str) -> str:
    """For the user: what became of the session when the command *text*, one to exit, opened
    *dialog*. "" for any other command, or without a dialog."""
    if text.strip() not in LEAVE or not dialog.strip():
        return ""
    if _tmux.confirms_exit(dialog):
        return "👋 it exits, and its background work stops"
    return "⚠️ not exited: it asked something first, closed unanswered. Exit it in its terminal"


class PaneLane(Lane):
    kind = "claude"
    name = "claude tmux pane"
    can = frozenset({"interrupt", "answer", "press", "attach"})  # it answers by keys, not by `answer`

    def __init__(self, fleet: _restart.Fleet | None, typer: Typer = _tmux.type_into) -> None:
        self.fleet, self.typer = fleet, typer
        self.found: dict[str, _unattached.Unattached] = {}
        self.views: dict[str, _unattached.View] = {}  # what each pane showed when last looked at
        self.looked: dict[str, datetime] = {}
        self.held: set[str] = set()  # listed here until another lane has them

    def has(self, sid: str) -> bool:
        return sid in self.found

    def rows(self, archived: bool = False) -> list[SessionRow]:
        return [] if archived else [
            _unattached.row(u, v) for u in self.found.values()
            if not ((v := self.views.get(u.id)) and v.gone and not (v.alive and u.id in self.held))]

    def feed(self, cards: list[Json], confirmed: bool = True,
             panes: Mapping[str, _tmux.Pane] | None = None) -> None:
        if not confirmed:  # a pane of then may hold anything now
            return
        self.found = _unattached.from_cards(cards)
        for sid, view in list(self.views.items()):
            if sid not in self.found or view.gone:
                self.views.pop(sid, None)
                self.looked.pop(sid, None)

    def refresh_activity(self) -> bool:
        now, before = datetime.now(), dict(self.views)
        due = [sid for sid in list(self.found) if (at := self.looked.get(sid)) is None
               or (now - at).total_seconds() > LOOK_EVERY]

        def one(sid: str) -> None:
            try:
                self._look(sid)
            except (OSError, LookupError):
                pass  # said when someone reads it
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(one, due))
        return self.views != before

    def _look(self, sid: str, seen: _unattached.View | None = None, key: str = "") -> Reading:
        """Look at the pane of *sid*, pressing *key* first if it still shows the dialog *seen*."""
        u = self.found.get(sid)
        if u is None or self.fleet is None:
            raise LookupError(f"{sid} is no longer listed")
        try:
            view = _unattached.look(self.fleet, u, seen, key)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as err:
            raise OSError(f"{u.pane}: {why(err)}") from err
        finally:
            self.looked[sid] = datetime.now()
        self.views[sid] = view
        return Reading(view=view)

    def peek(self, sid: str) -> Reading | None:
        view = self.views.get(sid)
        return Reading(view=view) if view is not None else None

    def read(self, sid: str, shown: Reading | None = None) -> Reading:
        return self._look(sid)

    def send(self, sid: str, text: str) -> Sent:
        try:  # a dialog may have opened since the last look: its keys would pick options
            reading = self._look(sid)
        except (OSError, LookupError) as err:
            raise NotSent(str(err)) from err
        view = self.views[sid]
        if view.dialog or not view.alive:
            raise NotSent("its pane asks something now" if view.alive else "it ended",
                          reading=reading)
        dialog = type_into_pane(self.typer, self.found[sid].pane, text, reading)
        return Sent(echoed=False, dialog=dialog, reading=reading, note=leaving(text, dialog))

    def press(self, sid: str, key: str) -> Reading:
        seen = self.views.get(sid)
        if seen is None:
            raise Refused("nothing pressed: its pane was not looked at yet")
        return self._look(sid, seen, key)

    def attach(self, sid: str) -> str:
        """Type `/rc` into its pane, unless something is asked there, and wait until Claude Code
        says that it is connected."""
        view = self._look(sid).view
        self.held.add(sid)
        try:
            if view is not None and not view.bridge:  # there, /rc opens a menu to disconnect it
                if view.dialog or not view.alive:
                    raise Refused("its pane asks something: answer it first" if view.alive
                                  else "it ended")
                type_into_pane(self.typer, self.found[sid].pane, "/rc")
                end = time.monotonic() + ATTACH_WAIT
                while (view := self._look(sid).view) and not view.bridge:
                    if time.monotonic() > end:
                        raise Refused(f"/rc typed, but it is not on Remote Control after "
                                      f"{ATTACH_WAIT} s: its screen may say why")
                    time.sleep(1)
        except BaseException:
            self.held.discard(sid)
            raise
        assert view is not None
        return "cse_" + view.bridge.removeprefix("session_")

    def release(self, sid: str) -> None:
        self.held.discard(sid)
        self.found = {k: u for k, u in self.found.items() if k != sid}

    def interrupt(self, sid: str) -> None:
        if (seen := self.views.get(sid)) is not None and seen.dialog:
            raise Refused("its pane asks something, where Escape means no: that is n")
        view = self.press(sid, "Escape").view
        if view is not None and view.alive and not view.pressed:
            raise Refused("nothing pressed: its pane shows something else now")

    def refusal(self, sid: str, operation: str) -> str:
        if operation in self.can:
            return ""
        u = self.found.get(sid)
        return f"not on Remote Control: do this in its tmux pane ({u.pane if u else 'gone'})"
