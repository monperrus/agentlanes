"""Every live agent session of the fleet in one list, and what can be done to each, whatever
lane reaches it: claude.ai (Remote Control), a tmux pane, or another harness's own channel.

`Agents` has no thread and no timer. Its methods that reach the network or a host block: a UI
calls them from worker threads. They return what they found or raise one of `FAILURES`, `NotSent`,
`NotStarted` or `NotTerminated`, and say nothing to the user themselves.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import httpx
from ccremote import ApiError, Credentials, CredentialsSource, _api, web_url

from . import _bridge, _diagnose, _lanes, _quota, _restart, _terminate, _tmux, _unattached
from ._accounts import Account
from ._hosts import why
from ._model import (
    MAY_ASK,
    NEEDS_YOU,
    Entry,
    Json,
    Permission,
    SessionRow,
    asks_you,
    last_assistant_text,
    render_event,
    select_sessions,
    seq,
)

# Finding an idle session's last message: the first page, the next ones, and how many. The
# later pages are large because hundreds of `init` events may follow the message.
ASK_EVENTS, ASK_EVENTS_MORE, ASK_PAGES = 20, 500, 10
# Opening a session reads older pages while its events show fewer than FILL_ENTRIES
# transcript entries: a worker that reconnects often leaves pages of `init` events only
FILL_ENTRIES, FILL_PAGES = 10, 20
API_FAILURES = (ApiError, httpx.HTTPError)
FAILURES = (*API_FAILURES, OSError, ValueError, KeyError, subprocess.SubprocessError)


def explain(err: Exception) -> str:
    """What went wrong, for a person."""
    return f"{err.status} {err.reason or ''}".strip() if isinstance(err, ApiError) else why(err)


class NotSent(Exception):
    """A message was not sent; its text says why. *maybe*: it may have been, nobody can tell.
    *view*: what the session's pane showed, when that is the reason."""

    def __init__(self, reason: str, maybe: bool = False,
                 view: _unattached.View | None = None) -> None:
        super().__init__(reason)
        self.maybe, self.view = maybe, view


class NotStarted(Exception):
    """An archived session was not started again; its text says why."""


@dataclass(frozen=True)
class Sent:
    """A message went out."""

    echoed: bool = True  # the session's transcript will show it
    dialog: str = ""  # the screen of the dialog that a slash command opened, closed since
    view: _unattached.View | None = None  # what the pane showed just before


@dataclass(frozen=True)
class Listing:
    """The Remote Control sessions of every account that answered."""

    live: list[SessionRow]
    archived: list[SessionRow]
    errors: list[str]  # accounts that failed, each said once until its error changes
    ok: bool  # at least one account answered


@dataclass(frozen=True)
class Asked:
    """What an idle session's last message was found to ask."""

    at: str  # the session's last_event_at when it was read
    seq: int  # newest event read
    asking: bool


class Agents:
    def __init__(self, http: httpx.Client, creds: CredentialsSource, *,
                 platform: str = "web_claude_ai",
                 panes: Callable[[], dict[str, _tmux.Pane]] | None = None,
                 typer: Callable[[_tmux.Pane, str], object] = _tmux.type_into,
                 fleet: _restart.Fleet | None = None,
                 accounts: Callable[[list[Account]], list[Account]] | None = None,
                 lanes: list[_lanes.Lane] | None = None) -> None:
        self.http = http
        self.platform = platform  # anthropic-client-platform: Claude Code takes us for a person
        # Other harnesses (Codex, agentknit), each on its own lane: read from the file it
        # writes, sent to over what it speaks (`_lanes`). They list from the cards of each
        # census (`adopt_census`), never one of their own.
        self.lanes = lanes or []
        self.lane_seen: dict[str, _lanes.Seen] = {}  # lane row id → what its transcript showed
        # Every account's sessions are listed; each session is driven with its account's
        # credentials. *creds* serves until *accounts* (discovery, given the accounts known so
        # far) finds any; without it, *creds* is the only account.
        self.find_accounts = accounts
        self.accounts: list[Account] = [Account("", "", "", "", creds)]
        self.account_of: dict[str, Account] = {}  # session id → its account
        self.account_errors: dict[str, str] = {}  # account uuid → error last said
        self.quotas: dict[str, _quota.Quota] = {}  # account uuid → its quota when last read
        # Reaches the hosts: starts an archived session again, ends a process
        self.fleet = fleet
        # Messages go into the session's tmux pane when *panes* is given (it maps cse_ ids to
        # panes, e.g. `Fleet.census`), else over the API on the phone's lane.
        self.find_panes, self.typer = panes, typer
        self.panes: dict[str, _tmux.Pane] = {}
        # Live sessions not on Remote Control, and what their panes showed when last looked at
        self.unattached: dict[str, _unattached.Unattached] = {}
        self.views: dict[str, _unattached.View] = {}
        self.asks: dict[str, Asked] = {}  # session in a MAY_ASK bucket → its last message
        self.starting: set[str] = set()  # sessions whose start is under way

    # --- accounts ------------------------------------------------------------

    def _creds(self, sid: str) -> Credentials:
        """Credentials of the account *sid* belongs to."""
        return (self.account_of.get(sid) or self.accounts[0]).creds()

    def refresh_accounts(self) -> bool:
        """Look for the accounts again; whether they changed."""
        found = self.find_accounts(self.accounts) if self.find_accounts is not None else []
        if not found or found == self.accounts:
            return False
        self.accounts = found
        return True

    def read_quota(self, acct: Account) -> None:
        """Read *acct*'s quota. A failure is kept in it, with the figures read before."""
        try:
            self.quotas[acct.uuid] = _quota.fetch(self.http, acct.creds())
        except FAILURES as err:
            self.quotas[acct.uuid] = _quota.failed(self.quotas.get(acct.uuid), explain(err))

    # --- the list ------------------------------------------------------------

    def refresh(self) -> Listing:
        """List every account's sessions. One that fails does not hide the others."""
        raw: list[Json] = []
        owners: dict[str, Account] = {}
        errors: list[str] = []
        several, ok = len(self.accounts) > 1, False
        for acct in list(self.accounts):
            try:
                mine = _api.list_sessions(self.http, acct.creds())
            except FAILURES as err:
                msg = explain(err)
                if self.account_errors.get(acct.uuid) != msg:
                    self.account_errors[acct.uuid] = msg
                    errors.append((f"{acct.label} ({acct.where}): " if acct.uuid else "") + msg)
                continue
            self.account_errors.pop(acct.uuid, None)
            ok = True
            for d in mine:
                owners[d["id"]] = acct
                raw.append({**d, "x_account": acct.label if several else "",
                            "x_host": self._host_of(d["id"])})
        if not ok:
            return Listing([], [], errors, ok)
        self.account_of = owners
        return Listing(select_sessions(raw, asking=self._asking(raw)),
                       select_sessions(raw, show_archived=True), errors, ok)

    def rows(self, attached: Iterable[SessionRow]) -> list[SessionRow]:
        """The live sessions of every lane, *attached* being the Remote Control ones: those that
        need you, then the latest activity first."""
        found = [_unattached.row(u, v) for u in self.unattached.values()
                 if not ((v := self.views.get(u.id)) and v.gone)]
        found += [r for lane in self.lanes for r in lane.rows()]
        rows = _lanes.by_activity([*found, *attached], self.lane_seen)
        return sorted(rows, key=lambda r: r.state != NEEDS_YOU)  # stable: each part keeps its order

    def _host_of(self, sid: str) -> str:
        """The host *sid* runs on (its pane in the last census), else last ran on."""
        if pane := self.panes.get(sid):
            return pane.host
        origin = self.fleet.origins.get(sid) if self.fleet is not None else None
        return origin.host if origin else ""

    def _asking(self, raw: list[Json]) -> set[str]:
        """Ids of the sessions in a `MAY_ASK` bucket that ask you something (`asks_you`).
        Reads a session's events only when it has new ones since the previous time."""
        idle = [d for d in raw if d.get("status_bucket") in MAY_ASK
                and d.get("status") != "archived" and d.get("connection_status") == "connected"]
        with ThreadPoolExecutor(max_workers=8) as pool:
            return {d["id"] for d, asking in zip(idle, pool.map(self._asks, idle), strict=True)
                    if asking}

    def _asks(self, d: Json) -> bool:
        sid, at = d["id"], d.get("last_event_at") or ""
        known = self.asks.get(sid, Asked("", -1, False))
        if known.at != at or not at:
            try:
                known = self.asks[sid] = self._read_asked(sid, at, known)
            except API_FAILURES:
                return False  # retried next time
        if d["status_bucket"] != "review_ready":  # done: an id there may be a settled question
            return known.asking
        pts = (d.get("external_metadata") or {}).get("post_turn_summary") or {}
        return known.asking or asks_you("", pts.get("needs_action"), d.get("status_line"))

    def _read_asked(self, sid: str, at: str, known: Asked) -> Asked:
        """Read *sid*'s events, newest first, back to its last message or to what *known*
        already covers. An idle session that reconnects adds an `init` event each time, so
        hundreds of them can follow the message."""
        newest, cursor, limit = known.seq, None, ASK_EVENTS
        for _ in range(ASK_PAGES):
            page, cursor = _api.events_page(self.http, self._creds(sid), sid, limit, "desc",
                                            cursor)
            newest = max([newest, *map(seq, page)])
            if text := last_assistant_text([e for e in page if seq(e) > known.seq]):
                return Asked(at, newest, asks_you(text))
            if cursor is None or any(seq(e) <= known.seq for e in page):
                break
            limit = ASK_EVENTS_MORE
        return Asked(at, newest, known.asking)

    # --- the census ----------------------------------------------------------

    def remember(self) -> bool:
        """List the other harnesses' sessions of an earlier start's census, until this one's is
        done; whether there was one."""
        cards = self.fleet.remembered_cards() if self.fleet is not None else []
        if cards:
            for lane in self.lanes:
                lane.feed(cards, confirmed=False)
        return bool(cards)

    def census(self) -> None:
        """Ask every host what runs there. `adopt_census` then puts it in the list."""
        if self.find_panes is not None:
            self.panes = self.find_panes()

    def adopt_census(self) -> None:
        """List what the last census found. Does not block; apart from `census` so that a UI
        changes the list on its own thread."""
        if self.fleet is None:
            return
        self.unattached = dict(self.fleet.unattached)
        self.views = {k: v for k, v in self.views.items() if k in self.unattached and not v.gone}
        for lane in self.lanes:  # the same census: what each other harness runs
            lane.feed(self.fleet.last_cards)

    def refresh_activity(self) -> bool:
        """When each session of another harness was last active and whether it asks you
        something; whether that changed."""
        seen = _lanes.look(self.lanes, dict(self.lane_seen))
        if seen == self.lane_seen:
            return False
        self.lane_seen = seen
        return True

    # --- one session: reading ------------------------------------------------

    def lane_of(self, sid: str | None) -> _lanes.Lane | None:
        """The lane of another harness that serves *sid*, None for a Claude session."""
        return next((lane for lane in self.lanes if sid in lane.targets), None)

    def read(self, sid: str) -> list[Entry]:
        """The end of the transcript of another harness's session."""
        lane = self.lane_of(sid)
        return lane.read(sid) if lane is not None else []

    def events(self, sid: str, limit: int, fill: bool = False) -> list[Json]:
        """The last *limit* events of a Remote Control session, in no order; with *fill*, older
        pages too while they show fewer than FILL_ENTRIES transcript entries."""
        found: list[Json] = []
        cursor: str | None = None
        for _ in range(FILL_PAGES if fill else 1):
            page, cursor = _api.events_page(self.http, self._creds(sid), sid, limit, "desc", cursor)
            found += page
            tools: dict[str, str] = {}
            shown = sum(len(render_event(e, tools)) for e in sorted(found, key=seq))
            if cursor is None or shown >= FILL_ENTRIES:
                break
        return found

    def look(self, sid: str) -> _unattached.View | None:
        """What the pane of a session not on Remote Control shows; None when it is not one."""
        u = self.unattached.get(sid)
        return _unattached.look(self.fleet, u) if u is not None and self.fleet is not None else None

    def dialog(self, sid: str | None) -> _unattached.View | None:
        """The last view of *sid* when it is not on Remote Control and its pane asks something."""
        view = self.views.get(sid or "")
        return view if view is not None and view.dialog and sid in self.unattached else None

    def url(self, sid: str) -> str:
        """Its page on claude.ai."""
        return web_url(sid)

    # --- one session: acting -------------------------------------------------

    def unmapped(self, sid: str) -> bool:
        """Whether a send would need a pane that the last census did not find: a new census
        may."""
        return (self.find_panes is not None and self.lane_of(sid) is None
                and sid not in self.unattached and sid not in self.panes)

    def send(self, sid: str, text: str) -> Sent:
        """Send *text* over the lane that reaches *sid*. Raises NotSent, or one of API_FAILURES;
        never falls back from a pane to the API."""
        if (lane := self.lane_of(sid)) is not None:
            try:
                lane.send(sid, text)
            except (OSError, ValueError, LookupError, subprocess.SubprocessError) as err:
                detail = getattr(err, "stderr", None) or str(err)
                raise NotSent(f"{lane.kind}: {detail.strip()}") from err
            return Sent()
        if self.find_panes is not None:
            return self._type(sid, text)
        if text.startswith("/"):  # the API lane hands it to the model as plain text
            raise NotSent("a slash command runs only when typed into its pane (--send-via tmux)")
        _api.send_user_message(self.http, self._creds(sid), sid, text, client_platform=self.platform)
        return Sent()

    def _type(self, sid: str, text: str) -> Sent:
        """Type *text* into *sid*'s tmux pane."""
        u, view = self.unattached.get(sid), None
        if u is not None:
            try:  # a dialog may have opened since the last look: its keys would pick options
                view = self.look(sid)
            except (OSError, ValueError, TypeError, subprocess.SubprocessError) as err:
                raise NotSent(f"{u.pane}: {why(err)}") from err
            if view is not None and (view.dialog or not view.alive):
                raise NotSent("its pane asks something now" if view.alive else "it ended",
                              view=view)
        pane = u.pane if u is not None else self.panes.get(sid)
        if pane is None:
            raise NotSent("no tmux pane known for this session")
        try:
            dialog = self.typer(pane, text)
        except _bridge.NoAnswer as err:
            raise NotSent(f"{err}. It may have been typed: look at its transcript or screen before "
                          "you send it again", maybe=True, view=view) from err
        except (OSError, subprocess.SubprocessError) as err:
            raise NotSent(f"tmux {pane}: {why(err)}", view=view) from err
        # a pane's session has no transcript here; a local command (/cost) never shows as sent
        return Sent(echoed=u is None and not text.startswith("/"), view=view,
                    dialog=dialog if isinstance(dialog, str) and u is None else "")

    def press(self, sid: str, key: str) -> _unattached.View | None:
        """Press *key* in the pane of *sid*, if it still shows the dialog of its last view
        (`View.pressed`); what the pane shows then."""
        u, seen = self.unattached.get(sid), self.views.get(sid)
        if u is None or seen is None or self.fleet is None:
            return None
        return _unattached.look(self.fleet, u, seen, key)

    def interrupt(self, sid: str) -> None:
        _api.send_control_request(self.http, self._creds(sid), sid, {"subtype": "interrupt"},
                                  client_platform=self.platform)

    def answer(self, sid: str, perm: Permission, response: Json) -> None:
        """Answer a permission prompt with an `allow` or `deny` *response*."""
        _api.send_control_response(self.http, self._creds(sid), sid, perm.request_id, response,
                                   client_platform=self.platform)

    def rename(self, sid: str, title: str) -> None:
        _api.update_session(self.http, self._creds(sid), sid, {"title": title})

    def archive(self, r: SessionRow) -> str:
        """Archive *r* once its process is gone; how that went. Archiving alone leaves the process
        running unseen: raises NotTerminated, and does not archive, when it may still run."""
        if self.fleet is None:
            raise _terminate.NotTerminated("no access to the hosts")
        how = _terminate.terminate(self.fleet, r.id, r.connected)
        _api.archive_session(self.http, self._creds(r.id), r.id)
        return how

    def restore(self, sid: str) -> None:
        """Take *sid* out of the archive. `start` also runs it again."""
        _api.unarchive_session(self.http, self._creds(sid), sid)

    def diagnose(self, sid: str) -> _diagnose.Diagnosis:
        """Ask the host of a disconnected session what became of it."""
        assert self.fleet is not None
        return _diagnose.diagnose(self.fleet, sid)

    def archive_disconnected(self, sid: str) -> bool:
        """Archive *sid* unless it has connected since, or is being started; whether it was."""
        creds = self._creds(sid)
        now = _api.get_session(self.http, creds, sid)
        if now.get("connection_status") == "connected" or sid in self.starting:
            return False
        _api.archive_session(self.http, creds, sid)
        return True

    def start(self, sid: str, title: str) -> tuple[_restart.Origin, str]:
        """Start an archived session again, restored, where it last ran: that place, and the name
        of its new tmux session. Raises NotStarted. The caller keeps *sid* in `starting`."""
        assert self.fleet is not None
        where = "the fleet hosts"
        try:
            origin = self.fleet.locate(sid)
            if origin is None:
                hosts = ", ".join(sorted(self.fleet.hosts | {self.fleet.here}))
                raise NotStarted(f"not started: no transcript bound to {sid} on {hosts}")
            where = origin.host
            diag = self.diagnose(sid)
            if diag.alive:  # archived from the phone, say: its process went on
                raise NotStarted(self._name_accounts(f"not started: {diag.headline}"))
            self.restore(sid)
            return origin, self.fleet.start(sid, origin, title)
        except FAILURES as err:
            raise NotStarted(self._name_accounts(f"not started on {where}: {explain(err)}")) from err

    def _name_accounts(self, text: str) -> str:
        """*text* with the label of each account whose uuid it names."""
        for acct in self.accounts:
            if acct.uuid:
                text = text.replace(acct.uuid, f"{acct.label} ({acct.uuid[:8]})")
        return text
