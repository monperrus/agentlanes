"""The lane to Claude Code sessions on Remote Control, over claude.ai: every account Claude Code is
logged in as, each session driven with its own account's credentials."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, replace

import httpx
from ccremote import Credentials, CredentialsSource, _api, web_url

from . import _diagnose, _quota, _restart, _terminate, _tmux
from ._accounts import Account
from ._base import API_FAILURES, FAILURES, Lane, NotSent, NotStarted, Reading, Sent, explain
from ._model import (
    LEAVE,
    MAY_ASK,
    NO_CACHE,
    Cache,
    Entry,
    Json,
    Permission,
    SessionRow,
    asks_you,
    cache_after,
    last_assistant_text,
    render_event,
    security_level,
    select_sessions,
    seq,
    track_permission,
)
from ._pane import Typer, leaving, type_into_pane

# Finding an idle session's last message: the first page, the next ones, and how many. The
# later pages are large because hundreds of `init` events may follow the message.
ASK_EVENTS, ASK_EVENTS_MORE, ASK_PAGES = 20, 500, 10
# Opening a session reads older pages while its events show fewer than FILL_ENTRIES
# transcript entries: a worker that reconnects often leaves pages of `init` events only
FILL_ENTRIES, FILL_PAGES = 10, 20
NEWS = 50  # newest events read once a session is open


@dataclass(frozen=True)
class Asked:
    """What an idle session's last message was found to ask, and what is left of its cache."""

    at: str  # the session's last_event_at when it was read
    seq: int  # newest event read
    asking: bool
    cache: Cache = NO_CACHE


class ClaudeLane(Lane):
    kind = "claude"
    name = "claude remote control"
    can = frozenset({"interrupt", "answer", "rename", "archive", "start", "open"})

    def __init__(self, http: httpx.Client, creds: CredentialsSource, *,
                 fleet: _restart.Fleet | None = None, platform: str = "web_claude_ai",
                 types: bool = False, typer: Typer = _tmux.type_into,
                 accounts: Callable[[list[Account]], list[Account]] | None = None,
                 history: int = 100) -> None:
        self.http, self.history = http, history  # events read when a session is opened
        self.platform = platform  # anthropic-client-platform: Claude Code takes us for a person
        # *creds* serves until *accounts* (discovery, given the accounts known so far) finds any;
        # without it, *creds* is the only account.
        self.find_accounts = accounts
        self.accounts: list[Account] = [Account("", "", "", "", creds)]
        self.account_of: dict[str, Account] = {}  # session id → its account
        self.account_errors: dict[str, str] = {}  # account uuid → error last said
        self._quotas: dict[str, _quota.Quota] = {}  # account uuid → its quota when last read
        # Reaches the hosts: starts an archived session again, ends a process
        self.fleet = fleet
        # A message is typed into the session's tmux pane when *types*, else it goes over the API,
        # on the phone's lane. Never from one to the other.
        self.types, self.typer = types, typer
        self.panes: Mapping[str, _tmux.Pane] = {}
        self.security: dict[str, str] = {}  # session → its security level, as the last census saw it
        self.live: list[SessionRow] = []
        self.archived: list[SessionRow] = []
        self.asks: dict[str, Asked] = {}  # idle session → its last message
        self.starting: set[str] = set()  # sessions whose start is under way

    # --- accounts --------------------------------------------------------------

    def _creds(self, sid: str) -> Credentials:
        """Credentials of the account *sid* belongs to."""
        return (self.account_of.get(sid) or self.accounts[0]).creds()

    def discover(self) -> bool:
        found = self.find_accounts(self.accounts) if self.find_accounts is not None else []
        if not found or found == self.accounts:
            return False
        self.accounts = found
        return True

    def owner(self, sid: str) -> str:
        acct = self.account_of.get(sid)
        return f"{acct.label} on {acct.where}" if acct and len(self.accounts) > 1 else ""

    def refresh_quotas(self) -> None:
        def one(acct: Account) -> None:
            try:
                self._quotas[acct.uuid] = _quota.fetch(self.http, acct.creds())
            except FAILURES as err:
                self._quotas[acct.uuid] = _quota.failed(self._quotas.get(acct.uuid), explain(err))
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(one, list(self.accounts)))

    def quotas(self) -> list[tuple[str, _quota.Quota]]:
        several = len(self.accounts) > 1
        return [(a.label if several else "", self._quotas[a.uuid]) for a in self.accounts
                if a.uuid in self._quotas]

    # --- the list --------------------------------------------------------------

    def has(self, sid: str) -> bool:
        return sid.startswith("cse_")

    def rows(self, archived: bool = False) -> list[SessionRow]:
        return self.archived if archived else self.live

    def feed(self, cards: list[Json], confirmed: bool = True,
             panes: Mapping[str, _tmux.Pane] | None = None) -> None:
        if confirmed:  # a pane of then may hold anything now
            self.panes = _tmux.panes_from_cards(cards) if panes is None else panes
            self.security = {sid: security_level(c.get("x-fleet") or {}) for c in cards
                             if (sid := _tmux.rc_session(c))}

    def refresh(self) -> list[str]:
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
                            "x_host": self._host_of(d["id"]),
                            "x_security": self.security.get(d["id"], "")})
        if ok:
            self.account_of = owners
            asking = self._asking(raw)
            self.live = [self._with_cache(r) for r in select_sessions(raw, asking=asking)]
            self.archived = select_sessions(raw, show_archived=True)
        return errors

    def _host_of(self, sid: str) -> str:
        """The host *sid* runs on (its pane in the last census), else last ran on."""
        if pane := self.panes.get(sid):
            return pane.host
        origin = self.fleet.origins.get(sid) if self.fleet is not None else None
        return origin.host if origin else ""

    def _asking(self, raw: list[Json]) -> set[str]:
        """Ids of the sessions in a `MAY_ASK` bucket that ask you something (`asks_you`).
        Reads the events of every idle session, for its cache too, but only when it has new ones
        since the previous time."""
        idle = [d for d in raw
                if (d.get("status_bucket") in MAY_ASK or d.get("worker_status") != "running")
                and d.get("status") != "archived" and d.get("connection_status") == "connected"]
        with ThreadPoolExecutor(max_workers=8) as pool:
            return {d["id"] for d, asking in zip(idle, pool.map(self._asks, idle), strict=True)
                    if asking}

    def _with_cache(self, r: SessionRow) -> SessionRow:
        known = self.asks.get(r.id)
        if known is None or r.worker_status == "running" or known.at != r.last_event_at:
            return r
        return replace(r, cache=known.cache)

    def _asks(self, d: Json) -> bool:
        sid, at = d["id"], d.get("last_event_at") or ""
        known = self.asks.get(sid, Asked("", -1, False))
        if known.at != at or not at:
            try:
                known = self.asks[sid] = self._read_asked(sid, at, known)
            except API_FAILURES:
                return False  # retried next time
        if d.get("status_bucket") not in MAY_ASK:
            return False
        if d["status_bucket"] != "review_ready":  # done: an id there may be a settled question
            return known.asking
        pts = (d.get("external_metadata") or {}).get("post_turn_summary") or {}
        return known.asking or asks_you("", pts.get("needs_action"), d.get("status_line"))

    def _read_asked(self, sid: str, at: str, known: Asked) -> Asked:
        """Read *sid*'s events, newest first, back to its last message or to what *known*
        already covers. An idle session that reconnects adds an `init` event each time, so
        hundreds of them can follow the message."""
        newest, cursor, limit = known.seq, None, ASK_EVENTS
        new: list[Json] = []
        for _ in range(ASK_PAGES):
            page, cursor = _api.events_page(self.http, self._creds(sid), sid, limit, "desc",
                                            cursor)
            newest = max([newest, *map(seq, page)])
            new += [e for e in page if seq(e) > known.seq]
            if text := last_assistant_text(new):
                return Asked(at, newest, asks_you(text), cache_after(new, known.cache))
            if cursor is None or any(seq(e) <= known.seq for e in page):
                break
            limit = ASK_EVENTS_MORE
        return Asked(at, newest, known.asking, cache_after(new, known.cache))

    # --- reading ---------------------------------------------------------------

    def read(self, sid: str, shown: Reading | None = None) -> Reading:
        events = self._events(sid) if shown is None else self._page(sid, NEWS)[0]
        shown = shown or Reading()
        cursor, tools, pending = shown.cursor, dict(shown.tools), dict(shown.pending)
        entries: list[Entry] = []
        for ev in sorted(events, key=seq):
            if seq(ev) > cursor:
                cursor = seq(ev)
                track_permission(pending, ev)
                entries += render_event(ev, tools)
        return shown if cursor == shown.cursor else Reading(
            (*shown.entries, *entries), pending, cursor=cursor, tools=tools)

    def _page(self, sid: str, limit: int, cursor: str | None = None) -> tuple[list[Json], str | None]:
        return _api.events_page(self.http, self._creds(sid), sid, limit, "desc", cursor)

    def _events(self, sid: str) -> list[Json]:
        """The last `history` events of *sid*, and older pages while they show too little."""
        found: list[Json] = []
        cursor: str | None = None
        for _ in range(FILL_PAGES):
            page, cursor = self._page(sid, self.history, cursor)
            found += page
            tools: dict[str, str] = {}
            shown = sum(len(render_event(e, tools)) for e in sorted(found, key=seq))
            if cursor is None or shown >= FILL_ENTRIES:
                break
        return found

    # --- acting ----------------------------------------------------------------

    def refusal(self, sid: str, operation: str) -> str:
        if operation == "attach":
            return "this session is on Remote Control already"
        return super().refusal(sid, operation)

    def needs_census(self, sid: str) -> bool:
        return self.types and sid not in self.panes

    def send(self, sid: str, text: str) -> Sent:
        command = text.startswith("/")
        if text.strip() in LEAVE and self.fleet is not None and not (
                self.types and sid in self.panes):
            return self._leave(self.fleet, sid)
        if self.types:
            if (pane := self.panes.get(sid)) is None:
                raise NotSent("no tmux pane known for this session")
            dialog = type_into_pane(self.typer, pane, text)
            return Sent(echoed=not command, dialog=dialog,  # /cost, say, never shows as sent
                        note=leaving(text, dialog))
        if command:  # the API hands it to the model as plain text
            raise NotSent("a slash command runs only when typed into its pane (--send-via tmux)")
        _api.send_user_message(self.http, self._creds(sid), sid, text, client_platform=self.platform)
        return Sent()

    def _leave(self, fleet: _restart.Fleet, sid: str) -> Sent:
        """End a session that has no pane to type `/exit` in: its process, on its host."""
        connected = any(r.id == sid and r.connected for r in self.live)
        try:
            how = _terminate.terminate(fleet, sid, connected)
        except _terminate.NotTerminated as err:
            raise NotSent(f"it has no tmux pane, and its process was not ended: {err}") from err
        with suppress(*API_FAILURES):  # else archived later, as any disconnected session
            _api.archive_session(self.http, self._creds(sid), sid)
        self.live = [r for r in self.live if r.id != sid]
        return Sent(echoed=False, left=True, note=how)

    def interrupt(self, sid: str) -> None:
        _api.send_control_request(self.http, self._creds(sid), sid, {"subtype": "interrupt"},
                                  client_platform=self.platform)

    def answer(self, sid: str, perm: Permission, response: Json) -> None:
        _api.send_control_response(self.http, self._creds(sid), sid, perm.request_id, response,
                                   client_platform=self.platform)

    def rename(self, sid: str, title: str) -> None:
        _api.update_session(self.http, self._creds(sid), sid, {"title": title})

    def url(self, sid: str) -> str:
        return web_url(sid)

    def archive(self, r: SessionRow) -> str:
        if self.fleet is None:
            raise _terminate.NotTerminated("no access to the hosts")
        how = _terminate.terminate(self.fleet, r.id, r.connected)
        _api.archive_session(self.http, self._creds(r.id), r.id)
        return how

    def restore(self, sid: str) -> None:
        _api.unarchive_session(self.http, self._creds(sid), sid)

    def stopped(self) -> list[SessionRow]:
        return [r for r in self.live if r.stopped] if self.fleet is not None else []

    def diagnose(self, sid: str) -> _diagnose.Diagnosis:
        assert self.fleet is not None
        return _diagnose.diagnose(self.fleet, sid)

    def archive_stopped(self, sid: str) -> bool:
        creds = self._creds(sid)
        now = _api.get_session(self.http, creds, sid)
        if now.get("connection_status") == "connected" or sid in self.starting:
            return False
        _api.archive_session(self.http, creds, sid)
        return True

    def start(self, sid: str, title: str) -> tuple[_restart.Origin, str]:
        if self.fleet is None:
            raise NotStarted("not started: no access to the hosts")
        where = "the fleet hosts"
        self.starting.add(sid)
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
        finally:
            self.starting.discard(sid)

    def _name_accounts(self, text: str) -> str:
        """*text* with the label of each account whose uuid it names."""
        for acct in self.accounts:
            if acct.uuid:
                text = text.replace(acct.uuid, f"{acct.label} ({acct.uuid[:8]})")
        return text
