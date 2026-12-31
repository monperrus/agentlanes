"""What a lane is: one way to reach the sessions of one harness.

A lane lists its sessions, reads what one shows, and sends to it. What else it can do to a session
(interrupt it, answer its prompts, archive it…) is in `can`; the rest is refused, with a reason.
Every method but `has`, `rows`, `peek`, `quotas`, `owner`, `stopped`, `refusal` and `feed` may block
on the network or a host.
"""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field

import httpx
from ccremote import ApiError

from ._diagnose import Diagnosis
from ._hosts import why
from ._model import Entry, Json, Permission, SessionRow
from ._quota import Quota
from ._restart import Origin
from ._tmux import Pane
from ._unattached import View

LEAVE = ("/exit", "/quit")  # for a lane to act on where the agent would take them as a prompt
API_FAILURES = (ApiError, httpx.HTTPError)
FAILURES = (*API_FAILURES, OSError, ValueError, LookupError, subprocess.SubprocessError)


def explain(err: Exception) -> str:
    """What went wrong, for a person."""
    return f"{err.status} {err.reason or ''}".strip() if isinstance(err, ApiError) else why(err)


@dataclass(frozen=True)
class Reading:
    """All that is known of what a session shows: its transcript, or its pane's screen. The next
    `read` starts from it."""

    entries: tuple[Entry, ...] = ()
    pending: Mapping[str, Permission] = field(default_factory=dict)  # open prompts, by request id
    view: View | None = None  # a session without a transcript: its pane, and the dialog open there
    cursor: int = -1  # how far the transcript was read; a lower one is an older reading
    tools: Mapping[str, str] = field(default_factory=dict)  # the lane's own: tool_use id → name

    @property
    def last_text(self) -> str:
        """What the agent said last; its pane's screen when that is all there is. "" when it said
        nothing yet."""
        if self.view is not None:
            return self.view.screen
        return next((e.text for e in reversed(self.entries) if e.kind == "assistant"), "")


@dataclass(frozen=True)
class Sent:
    """A message went out."""

    echoed: bool = True  # the session's transcript will show it
    dialog: str = ""  # the screen of the dialog that a slash command opened, closed since
    reading: Reading | None = None  # what the session showed just before
    left: bool = False  # it was a command to leave the session, which is no longer listed
    note: str = ""  # what became of the session, for the user


class NotSent(Exception):
    """A message was not sent; its text says why. *maybe*: it may have been, nobody can tell.
    *reading*: what the session showed, when that is the reason."""

    def __init__(self, reason: str, maybe: bool = False, reading: Reading | None = None) -> None:
        super().__init__(reason)
        self.maybe, self.reading = maybe, reading


class NotStarted(Exception):
    """An archived session was not started again; its text says why."""


class Refused(Exception):
    """The lane does not do this, or not now; its text says why."""


class Lane:
    kind = ""  # the harness, as `SessionRow.harness`; or what several are reached over
    name = ""  # which lane, for people; `kind` when empty, as for a harness with one lane
    # interrupt, answer (permission prompts), press (a key in its pane), rename, archive (and
    # restore), start (an archived session again), open (its web page), attach (to Remote Control)
    can: frozenset[str] = frozenset()

    # --- the list: every lane has `has`, `rows` and `feed` ---------------------

    def has(self, sid: str) -> bool:
        """Whether this lane serves *sid*."""
        raise NotImplementedError

    def rows(self, archived: bool = False) -> list[SessionRow]:
        """Its live sessions, or its archived ones, as last found."""
        raise NotImplementedError

    def feed(self, cards: list[Json], confirmed: bool = True,
             panes: Mapping[str, Pane] | None = None) -> None:
        """The cards of a census. A lane never runs one: it takes about 30 s, and serves them all.
        Not *confirmed*: the census of an earlier start, whose sessions may have ended since.
        *panes*: session → tmux pane, when known otherwise than from the cards."""
        raise NotImplementedError

    def refresh(self) -> list[str]:
        """List again from the lane's own source, if it has one besides the census; what failed,
        each failure once until it changes."""
        return []

    def refresh_activity(self) -> bool:
        """Look at when its sessions were last active and which need you, when only their hosts
        can say; whether that changed."""
        return False

    # --- one session: every lane has `read` and `send` -------------------------

    def read(self, sid: str, shown: Reading | None = None) -> Reading:
        """What *sid* shows now, *shown* being the reading before; one of FAILURES otherwise."""
        raise NotImplementedError

    def send(self, sid: str, text: str) -> Sent:
        """Send *text*. Raises NotSent or one of FAILURES."""
        raise NotImplementedError

    def peek(self, sid: str) -> Reading | None:
        """What *sid* showed when last looked at, if that is kept."""
        return None

    def needs_census(self, sid: str) -> bool:
        """Whether a send needs what the last census did not find, and a new one may."""
        return False

    # --- what only some lanes do -----------------------------------------------

    def refusal(self, sid: str, operation: str) -> str:
        """Why this lane does not do *operation* to *sid*; "" when it does."""
        if operation in self.can:
            return ""
        if operation == "attach":
            return f"{self.kind} session: only a Claude one in the tmux lane goes to Remote Control"
        return f"{self.kind} session: " + (
            "no interrupt over this lane" if operation == "interrupt"
            else "this key is for Claude sessions only")

    def interrupt(self, sid: str) -> None:
        raise Refused(self.refusal(sid, "interrupt"))

    def answer(self, sid: str, perm: Permission, response: Json) -> None:
        """Answer a permission prompt with an `allow` or `deny` *response*."""
        raise Refused(self.refusal(sid, "answer"))

    def press(self, sid: str, key: str) -> Reading:
        """Press *key* in its pane, if that still shows the dialog last seen (`View.pressed`)."""
        raise Refused(self.refusal(sid, "press"))

    def rename(self, sid: str, title: str) -> None:
        raise Refused(self.refusal(sid, "rename"))

    def archive(self, r: SessionRow) -> str:
        """Archive *r* once its process is gone; how that went. Archiving alone leaves the process
        running unseen: raises NotTerminated, and does not archive, when it may still run."""
        raise Refused(self.refusal(r.id, "archive"))

    def restore(self, sid: str) -> None:
        """Take *sid* out of the archive. `start` also runs it again."""
        raise Refused(self.refusal(sid, "archive"))

    def start(self, sid: str, title: str) -> tuple[Origin, str]:
        """Start an archived session again, restored, where it last ran: that place, and the name
        of its new tmux session. Raises NotStarted."""
        raise Refused(self.refusal(sid, "start"))

    def url(self, sid: str) -> str:
        """Its web page."""
        raise Refused(self.refusal(sid, "open"))

    def attach(self, sid: str) -> str:
        """Have *sid* connect to Remote Control; the row id it has there. Its row here stays until
        `release`. Raises Refused, NotSent or one of FAILURES."""
        raise Refused(self.refusal(sid, "attach"))

    def release(self, sid: str) -> None:
        """Another lane lists *sid* now: stop listing it here."""

    def stopped(self) -> list[SessionRow]:
        """Its live sessions that no process may run any more: to `diagnose`, then archive."""
        return []

    def diagnose(self, sid: str) -> Diagnosis:
        """Ask the host of a stopped session what became of it."""
        raise Refused(self.refusal(sid, "archive"))

    def archive_stopped(self, sid: str) -> bool:
        """Archive *sid* unless it runs again or is being started; whether it was."""
        raise Refused(self.refusal(sid, "archive"))

    # --- the accounts behind it, if any ----------------------------------------

    def discover(self) -> bool:
        """Look for its accounts again; whether they changed."""
        return False

    def owner(self, sid: str) -> str:
        """Which account *sid* belongs to; "" when there is only one."""
        return ""

    def refresh_quotas(self) -> None:
        """Read how much of each account's quota is used. A failure is kept in the quota."""

    def quotas(self) -> list[tuple[str, Quota]]:
        """(account label, quota when last read)."""
        return []
