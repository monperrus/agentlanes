"""Every live agent session of the fleet in one list, and what can be done to each: `Agents` asks
the lane that serves it, and knows no lane in particular.

It has no thread and no timer. What reaches the network or a host blocks: a UI calls it from worker
threads. It returns what it found or raises, and says nothing to the user itself.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor

from . import _restart, _tmux
from ._base import FAILURES, Lane, NotSent, Reading, Refused, Sent, explain
from ._diagnose import Diagnosis
from ._model import NEEDS_YOU, Json, Permission, SessionRow, by_activity
from ._quota import Quota


class Agents:
    def __init__(self, lanes: Iterable[Lane], fleet: _restart.Fleet | None = None,
                 panes: Callable[[], dict[str, _tmux.Pane]] | None = None) -> None:
        """*panes* runs the census (`Fleet.census`) and gives the pane of each session; without
        it there is none, and only what the lanes find by themselves is listed."""
        self.lanes, self.fleet, self.find_panes = list(lanes), fleet, panes

    # --- the list ------------------------------------------------------------

    def rows(self, archived: bool = False, keep: str | None = None) -> list[SessionRow]:
        """The sessions of every lane, as last found: those that need you, then the latest activity
        first. A stopped one is left out, unless it is *keep*. Does not block."""
        rows = by_activity(r for lane in self.lanes for r in lane.rows(archived)
                           if not r.stopped or r.id == keep)
        # stable: each part keeps its order
        return rows if archived else sorted(rows, key=lambda r: r.state != NEEDS_YOU)

    def refresh(self) -> list[str]:
        """List again what the lanes find by themselves; what failed."""
        return [error for lane in self.lanes for error in lane.refresh()]

    def refresh_activity(self) -> bool:
        """Ask the hosts when each session was last active and which need you; whether that
        changed."""
        with ThreadPoolExecutor(max_workers=8) as pool:
            return any(list(pool.map(lambda lane: lane.refresh_activity(), self.lanes)))

    def remember(self) -> bool:
        """List the sessions of an earlier start's census, until this one's is done; whether there
        was one."""
        cards = self.fleet.remembered_cards() if self.fleet is not None else []
        if cards:
            self._feed(cards, confirmed=False)
        return bool(cards)

    def census(self) -> None:
        """Ask every host what runs there, about 30 s, and list it."""
        if self.find_panes is not None:
            panes = self.find_panes()
            self._feed(self.fleet.last_cards if self.fleet is not None else [], panes=panes)

    def _feed(self, cards: list[Json], confirmed: bool = True,
              panes: dict[str, _tmux.Pane] | None = None) -> None:
        for lane in self.lanes:
            lane.feed(cards, confirmed, panes)

    def stopped(self) -> list[SessionRow]:
        """The sessions that no process may run any more: to `diagnose`, then archive."""
        return [r for lane in self.lanes for r in lane.stopped()]

    # --- accounts ------------------------------------------------------------

    def discover(self) -> bool:
        """Look for the accounts again; whether they changed."""
        changed = [lane.discover() for lane in self.lanes]
        return any(changed)

    def refresh_quotas(self) -> None:
        for lane in self.lanes:
            lane.refresh_quotas()

    def quotas(self) -> list[tuple[str, Quota]]:
        return [q for lane in self.lanes for q in lane.quotas()]

    # --- one session ---------------------------------------------------------

    def lane_of(self, sid: str | None) -> Lane | None:
        """The lane that serves *sid*; None when no lane does any more."""
        return next((lane for lane in self.lanes if sid is not None and lane.has(sid)), None)

    def lane_name(self, sid: str) -> str:
        """What to call the lane that serves *sid*; "" when no lane does any more."""
        return lane.name or lane.kind if (lane := self.lane_of(sid)) is not None else ""

    def _lane(self, sid: str) -> Lane:
        if (lane := self.lane_of(sid)) is None:
            raise Refused("this session is no longer listed")
        return lane

    def refusal(self, sid: str | None, operation: str) -> str:
        """Why *operation* (`Lane.can`) cannot be done to *sid*; "" when it can."""
        lane = self.lane_of(sid)
        return lane.refusal(sid, operation) if lane is not None and sid is not None else ""

    def owner(self, sid: str) -> str:
        return lane.owner(sid) if (lane := self.lane_of(sid)) is not None else ""

    def peek(self, sid: str) -> Reading | None:
        return lane.peek(sid) if (lane := self.lane_of(sid)) is not None else None

    def read(self, sid: str, shown: Reading | None = None) -> Reading:
        """What *sid* shows now, *shown* being the reading before. One no longer listed shows what
        it did."""
        lane = self.lane_of(sid)
        return lane.read(sid, shown) if lane is not None else shown or Reading()

    def send(self, sid: str, text: str) -> Sent:
        """Send *text* over the lane that serves *sid*, after a new census if that is what it takes.
        Raises NotSent, whatever went wrong."""
        lane = self.lane_of(sid)
        if lane is None:
            raise NotSent("this session is no longer listed")
        if lane.needs_census(sid):
            try:
                self.census()
            except FAILURES as err:
                raise NotSent(f"this session needs a new census first, and it failed: "
                              f"{explain(err)}") from err
        try:
            return lane.send(sid, text)
        except FAILURES as err:
            raise NotSent(f"{lane.kind}: {explain(err)}") from err

    def attach(self, sid: str) -> str:
        """Put *sid*, which only a tmux pane reaches, on Remote Control; its row id there. Its old
        row goes once the new one is listed, and stays otherwise. Raises Refused, NotSent or one
        of FAILURES."""
        lane = self._lane(sid)
        new, failed = lane.attach(sid), ""
        for wait in (0, 1, 2, 4, 8):
            time.sleep(wait)
            failed = "; ".join(self.refresh()) or failed
            if any(r.id == new for r in self.rows()):
                lane.release(sid)
                return new
        raise Refused("it is on Remote Control, but no account known here lists it"
                      + (f": {failed}" if failed else ""))

    def interrupt(self, sid: str) -> None:
        self._lane(sid).interrupt(sid)

    def answer(self, sid: str, perm: Permission, response: Json) -> None:
        self._lane(sid).answer(sid, perm, response)

    def press(self, sid: str, key: str) -> Reading:
        return self._lane(sid).press(sid, key)

    def rename(self, sid: str, title: str) -> None:
        self._lane(sid).rename(sid, title)

    def archive(self, r: SessionRow) -> str:
        return self._lane(r.id).archive(r)

    def restore(self, sid: str) -> None:
        self._lane(sid).restore(sid)

    def start(self, sid: str, title: str) -> tuple[_restart.Origin, str]:
        return self._lane(sid).start(sid, title)

    def url(self, sid: str) -> str:
        return self._lane(sid).url(sid)

    def diagnose(self, sid: str) -> Diagnosis:
        return self._lane(sid).diagnose(sid)

    def archive_stopped(self, sid: str) -> bool:
        return self._lane(sid).archive_stopped(sid)
