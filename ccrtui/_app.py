"""Textual app: session list on the left, transcript of the highlighted session on the
right, an input box to talk to it (typed into its tmux pane, or over the API). Network
calls and tmux typing run in worker threads."""

from __future__ import annotations

import os
import re
import subprocess
import webbrowser
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar, Self, cast

import httpx
from ccremote import ApiError, Credentials, CredentialsSource, _api, web_url
from rich.console import RenderableType
from rich.markdown import Markdown
from rich.text import Text
from textual import on, work
from textual.actions import SkipAction
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.message import Message
from textual.notifications import SeverityLevel
from textual.screen import ModalScreen
from textual.selection import Selection
from textual.strip import Strip
from textual.widgets import DataTable, Footer, Input, Label, RichLog, Static, TextArea

from . import _bridge, _diagnose, _lanes, _quota, _restart, _terminate, _tmux, _unattached, _unwrap
from ._accounts import Account
from ._model import (
    MAY_ASK,
    NEEDS_YOU,
    Entry,
    Json,
    Permission,
    SessionRow,
    age,
    allow,
    answer_for,
    asks_you,
    deny,
    footer,
    last_assistant_text,
    render_event,
    select_sessions,
    seq,
    track_permission,
)

# Finding an idle session's last message: the first page, the next ones, and how many. The
# later pages are large because hundreds of `init` events may follow the message.
ASK_EVENTS, ASK_EVENTS_MORE, ASK_PAGES = 20, 500, 10
DIALOG_LINES = 25  # last lines of a closed slash-command dialog shown
SENT_POLLS = (0.0, 1.0, 2.0, 4.0, 8.0)  # seconds after a send to read the transcript again
POLL_EVENTS = 50  # newest events fetched per poll of the open session
# Opening a session reads older pages while its events show fewer than FILL_ENTRIES
# transcript entries: a worker that reconnects often leaves pages of `init` events only
FILL_ENTRIES, FILL_PAGES = 10, 20
DIAGNOSE_EVERY = 300  # seconds before a disconnected session's host is asked about it again
START_GRACE = 180  # seconds a session just started has to connect before it may be archived
PANES_EVERY = 300  # seconds between fleet censuses (one takes ~30 s) mapping sessions to panes
ACTIVITY_EVERY = 15  # seconds between looks at when the lane sessions were last active
QUOTA_EVERY = 300  # seconds between reads of the accounts' quotas
LOOK_EVERY = 60  # seconds between looks at the pane of a session not on Remote Control
ATTACHED = ("result", "error")  # stick to the tool call above; every other entry gets a blank line


def desktop_clipboard(text: str) -> bool:
    """Put *text* on the desktop clipboard (wl-copy, xclip or xsel); False when there is no
    display or no tool took it."""
    tools = []
    if os.environ.get("WAYLAND_DISPLAY"):
        tools.append(["wl-copy"])
    if os.environ.get("DISPLAY"):
        tools += [["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]]
    for argv in tools:
        try:  # the tool forks to serve the selection: no pipe may stay open, or run() waits
            subprocess.run(argv, input=text.encode(), stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=True, timeout=5)
            return True
        except (OSError, subprocess.SubprocessError):
            continue
    return False


def render_entry(e: Entry) -> RenderableType:
    if e.kind == "assistant":
        return Markdown(e.text)
    styles = {
        "you": ("📱 you ", "bold cyan"), "peer": (f"🔀 {e.who} ", "bold magenta"),
        "prompt": ("⌨️  ", "bold"), "tool": (f"🔧 {e.who} ", "green"),
        "result": ("   ↳ ", "dim"), "error": ("   ↳ ❌ ", "red"),
        "task": ("⏳ ", "dim italic"), "thinking": ("💭 ", "dim italic"),
        "permission": (f"✋ permission asked: {e.who} ", "bold yellow"),
        "turn": ("── end of turn ", "dim"),
    }
    prefix, style = styles.get(e.kind, ("", ""))
    body = "" if e.kind == "turn" else e.text
    return Text(prefix, style=style) + Text(body, style="" if e.kind in ("you", "peer") else style)


@dataclass(frozen=True)
class Asked:
    """What an idle session's last message was found to ask."""
    at: str  # the session's last_event_at when it was read
    seq: int  # newest event read
    asking: bool


class Transcript(RichLog):
    """RichLog whose text can be selected with the mouse and copied with Ctrl+G.
    Textual's RichLog renders strips without content offsets and has no
    `get_selection`, so a drag over it selects nothing.

    `following`: new entries scroll into view, until the reader scrolls up and until they
    are back at the end. Kept as a flag, since a panel that grows above or below also
    moves the end away from the view, without the reader having left it."""

    following = True

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._written: list[tuple[int, int, RenderableType]] = []  # first row, end, content

    def write(self, content: RenderableType | object, *args: Any, **kwargs: Any) -> Self:
        start = len(self.lines)
        super().write(content, *args, **kwargs)
        if len(self.lines) > start:  # else deferred: written again once the size is known
            self._written.append((start, len(self.lines), cast(RenderableType, content)))
        return self

    def clear(self) -> Self:
        self._written.clear()
        return super().clear()

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if new_value >= self.max_scroll_y:
            self.following = True
        elif new_value < old_value:
            self.following = False

    def _render_line(self, y: int, scroll_x: int, width: int) -> Strip:
        line = super()._render_line(y, scroll_x, width)
        if y < len(self.lines) and (sel := self.text_selection) is not None \
                and (span := sel.get_span(y)) is not None:
            start, end = span
            end = self.lines[y].cell_length if end == -1 else end
            a, b = max(start - scroll_x, 0), max(end - scroll_x, 0)
            if b > a:
                style = self.screen.get_component_rich_style("screen--selection")
                # crop, not divide: divide returns fewer parts than cuts when a cut
                # passes the strip's end (a line wider than the view) or splits ⌨ from
                # its zero-width variation selector (rich's Segment.divide)
                line = Strip.join([line.crop(0, a), line.crop(a, b).apply_style(style),
                                   line.crop(b)])
        return line.apply_offsets(scroll_x, y)

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        """The selected text, without the line breaks that wrapping inserted: a command
        wider than the pane is pasted as one line."""
        rows = [strip.text.rstrip() for strip in self.lines]
        spans = {y: span for y in range(len(rows)) if (span := selection.get_span(y))}
        breaks: dict[int, str] = {}
        for start, stop, content in self._written:
            if any(y in spans for y in range(start, stop)):
                found = _unwrap.soft_breaks(rows[start:stop], content, self.app.console)
                breaks.update({start + y: gap for y, gap in found.items()})
        text = ""
        for i, (y, (a, b)) in enumerate(spans.items()):
            part = rows[y][a:None if b == -1 else b]
            if i and y in breaks:
                text += breaks[y] + part.lstrip()
            else:
                text += ("\n" if i else "") + part
        return text, "\n"

    def selection_updated(self, selection: Selection | None) -> None:
        self._line_cache.clear()
        self.refresh()


class MessageBox(TextArea):
    """Message input: wraps and grows with its text; Enter sends, Ctrl+J breaks the line,
    Ctrl+L empties it (Ctrl+Z brings the text back)."""

    # Priority: before TextArea's own handling of the key, which inserts a line break
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("enter", "submit", "Send", priority=True),
        Binding("ctrl+j", "new_line", "New line", priority=True),
        Binding("ctrl+l", "clear", "Clear", priority=True),
    ]

    class Submitted(Message):
        def __init__(self, box: MessageBox, value: str) -> None:
            super().__init__()
            self.box, self.value = box, value

        @property
        def control(self) -> MessageBox:
            return self.box

    def action_submit(self) -> None:
        self.post_message(self.Submitted(self, self.text))

    def action_new_line(self) -> None:
        self.insert("\n")

    def action_clear(self) -> None:
        self.clear()


class AskScreen(ModalScreen[dict[str, str] | None]):
    """AskUserQuestion: one question at a time; dismisses with question → answer."""

    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, questions: list[dict[str, Any]]) -> None:
        super().__init__()
        self.questions = questions
        self.answers: dict[str, str] = {}

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(id="question")
            yield Input(placeholder="option number(s), or your own answer", id="answer")

    def on_mount(self) -> None:
        self._show()

    def _show(self) -> None:
        q = self.questions[len(self.answers)]
        text = Text(q.get("question", ""), style="bold")
        for i, o in enumerate(q.get("options") or [], 1):
            text.append(f"\n{i}. {o.get('label', '')}", style="cyan")
            if o.get("description"):
                text.append(f"\n   {o['description']}", style="dim")
        if q.get("multiSelect"):
            text.append("\n(several: 1,3)", style="dim")
        self.query_one("#question", Static).update(text)

    @on(Input.Submitted)
    def done(self, ev: Input.Submitted) -> None:
        if not ev.value.strip():
            return
        q = self.questions[len(self.answers)]
        self.answers[q.get("question", "")] = answer_for(q, ev.value)
        ev.input.value = ""
        if len(self.answers) == len(self.questions):
            self.dismiss(self.answers)
        else:
            self._show()

    def action_cancel(self) -> None:
        self.dismiss(None)


class Prompt(ModalScreen[str | None]):
    """One-line question; dismisses with the answer, or None on escape."""

    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, question: str, value: str = "") -> None:
        super().__init__()
        self.question, self.value = question, value

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self.question, markup=False)
            yield Input(self.value, id="answer")

    @on(Input.Submitted)
    def done(self, ev: Input.Submitted) -> None:
        self.dismiss(ev.value)

    def action_cancel(self) -> None:
        self.dismiss(None)


class RemoteSessions(App[None]):
    TITLE = "Claude Remote Control"
    CSS = """
    #left { width: auto; max-width: 50%; height: 1fr; }
    #sessions { width: auto; max-width: 100%; height: 1fr; }
    #quota { width: auto; max-width: 100%; height: auto; padding: 0 1; background: $boost; }
    #right { width: 1fr; height: 1fr; }
    #info { height: auto; padding: 0 1; background: $boost; }
    #pending { height: auto; padding: 0 1; background: $warning 30%; display: none; }
    #log { height: 1fr; padding: 0 1; }
    #outbox { height: auto; max-height: 30%; padding: 0 1; color: $text-muted; display: none; }
    #msg { height: auto; max-height: 50%; }
    #meter { height: auto; padding: 0 1; color: $text-muted; }
    Prompt { align: center middle; }
    #dialog { width: 70; height: auto; padding: 1 2; border: thick $accent; background: $surface; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        # The footer shows these in this order, those that work where the focus is; a
        # narrow terminal cuts the last ones
        Binding("f2", "toggle_keys", "Hide keys", priority=True),
        Binding("tab", "toggle_focus", "List/message", priority=True),
        Binding("y", "allow", "Allow/answer"),
        Binding("n", "deny", "Deny"),
        Binding("i", "interrupt", "Interrupt"),
        Binding("x", "archive", "Archive/restore"),
        Binding("q", "quit", "Quit"),
        Binding("a", "toggle_archived", "Archived"),
        Binding("e", "rename", "Rename"),
        Binding("s", "start", "Start archived"),
        Binding("o", "open_web", "Open web"),
        Binding("r", "refresh", "Refresh"),
        Binding("m", "focus_input", "Message", show=False),
        Binding("escape", "focus_list", "List", show=False),
        Binding("shift+tab", "toggle_focus", "List/message", show=False, priority=True),
        Binding("pageup", "page(-1)", "Transcript up", show=False, priority=True),
        Binding("pagedown", "page(1)", "Transcript down", show=False, priority=True),
        Binding("ctrl+g", "copy_selection", "Copy", priority=True),
        # Priority: hides Textual's own Ctrl+C, which copies, in the screens and text fields
        Binding("ctrl+c", "help_quit", show=False, priority=True, system=True),
    ]

    def __init__(self, http: httpx.Client, creds: CredentialsSource, interval: float = 5.0,
                 history: int = 100, platform: str = "web_claude_ai",
                 panes: Callable[[], dict[str, _tmux.Pane]] | None = None,
                 typer: Callable[[_tmux.Pane, str], object] = _tmux.type_into,
                 restarter: _restart.Fleet | None = None,
                 accounts: Callable[[list[Account]], list[Account]] | None = None,
                 lanes: list[_lanes.Lane] | None = None) -> None:
        super().__init__()
        # Other harnesses (Codex, agentknit), each on its own lane: listed beside the Claude
        # sessions, read from the file it writes, sent to over what it speaks (`_lanes`).
        # They list from the cards of each census (`_found_unattached`), never one of their own.
        self.lanes = lanes or []
        self.lane_seen: dict[str, _lanes.Seen] = {}  # lane row id → what its transcript showed
        # Every account's sessions are listed; each session is driven with its account's
        # credentials. *creds* serves until *accounts* (discovery, rerun after each census,
        # given the accounts known so far) finds any; without it, *creds* is the only account.
        self.find_accounts = accounts
        self.accounts: list[Account] = [Account("", "", "", "", creds)]
        self.account_of: dict[str, Account] = {}  # session id → its account
        self.account_errors: dict[str, str] = {}  # account uuid → error last shown
        self.quotas: dict[str, _quota.Quota] = {}  # account uuid → its quota when last read
        # Reaches the hosts: starts an archived session again (`s`), ends a process (`x`)
        self.restarter = restarter
        self.starting: set[str] = set()  # sessions whose start is under way
        self.started: dict[str, datetime] = {}  # session → when it was last started
        # What the hosts of the disconnected sessions said: they are not listed, and
        # archived once their host says that no process runs them
        self.diagnoses: dict[str, _diagnose.Diagnosis] = {}
        self.diagnosing: set[str] = set()
        # Messages you type go into the session's tmux pane when *panes* is given (it maps
        # cse_ ids to panes, e.g. `_tmux.census`), else over the API on the phone's lane.
        self.find_panes, self.typer = panes, typer
        self.desktop_clipboard: Callable[[str], bool] = desktop_clipboard
        self.panes: dict[str, _tmux.Pane] = {}
        # Live sessions not on Remote Control, and what their panes showed when last looked at
        self.unattached: dict[str, _unattached.Unattached] = {}
        self.views: dict[str, _unattached.View] = {}
        self.looked: dict[str, datetime] = {}
        self.looking: set[str] = set()
        self.look_errors: dict[str, str] = {}
        self.platform = platform  # anthropic-client-platform: Claude Code takes us for a person
        self.http = http
        self.interval, self.history = interval, history
        self.show_archived = False
        self.rows: list[SessionRow] = []
        self.current: str | None = None  # session whose transcript is shown
        self.drafts: dict[str, str] = {}  # session → unsent text typed for it
        self.outbox: dict[str, list[str]] = {}  # session → sent texts its transcript lacks yet
        self.last_seq = 0
        self.pending: dict[str, Permission] = {}  # open can_use_tool requests of `current`
        self.tools: dict[str, str] = {}  # tool_use id → tool name, in `current`'s transcript
        self.asks: dict[str, Asked] = {}  # session in a MAY_ASK bucket → its last message

    def compose(self) -> ComposeResult:
        with Horizontal():
            with Vertical(id="left"):
                yield DataTable(id="sessions", cursor_type="row", zebra_stripes=True,
                                header_height=2)
                yield Static(id="quota")
            with Vertical(id="right"):
                yield Static(id="info")
                yield Static(id="pending")
                yield Transcript(id="log", wrap=True, markup=False, auto_scroll=True)
                yield Static(id="outbox")
                yield MessageBox(placeholder="message to the highlighted session "
                                             "(Enter sends, Ctrl+J new line)",
                                 soft_wrap=True, show_line_numbers=False,
                                 highlight_cursor_line=False, id="msg")
                yield Static(id="meter")
        yield Footer()

    def on_mount(self) -> None:
        t = self.query_one("#sessions", DataTable)
        t.add_columns("", "title\ntype · where", "idle\nage")
        if self.restarter is not None and (cards := self.restarter.remembered_cards()):
            for lane in self.lanes:  # until the census is done
                lane.feed(cards, confirmed=False)
            self._show_rows([])
        self.action_refresh()
        self.refresh_quotas()
        self.set_interval(QUOTA_EVERY, self.refresh_quotas)
        self.set_interval(60, self._show_quotas)  # the time left until each reset
        if self.find_accounts is not None:
            self.refresh_accounts()
        self.set_interval(self.interval, self.poll)
        if self.find_panes is not None:
            self.refresh_panes()
            self.set_interval(PANES_EVERY, self.refresh_panes)
        if self.lanes:
            self.refresh_activity()
            self.set_interval(ACTIVITY_EVERY, self.refresh_activity)

    # --- data ----------------------------------------------------------------

    def _later(self, fn: Callable[..., object], *args: object) -> None:
        """Run *fn* on the UI thread from a worker thread. A fetch that lands while the
        app shuts down has no screen left to draw on: drop it."""
        def guarded() -> None:
            try:
                fn(*args)
            except NoMatches:
                pass
        try:
            self.call_from_thread(guarded)
        except RuntimeError:  # app no longer running
            pass

    def action_copy_selection(self) -> None:
        """The selection of the focused text field, else the one made with the mouse."""
        field = self.focused
        if isinstance(field, (Input, TextArea)) and field.selected_text:
            self.copy_to_clipboard(field.selected_text)
        elif text := self.screen.get_selected_text():
            self.copy_to_clipboard(text)

    def copy_to_clipboard(self, text: str) -> None:
        """OSC 52 (Textual's way: reaches a terminal that honours it, through tmux with
        `set-clipboard on`), and the desktop clipboard when there is one, which does not
        depend on the terminal: VTE terminals (GNOME Terminal) ignore OSC 52."""
        super().copy_to_clipboard(text)
        desktop = self.desktop_clipboard(text)
        self.notify(f"📋 copied {len(text)} characters" + ("" if desktop else " (OSC 52 only)"))

    def notify(self, message: str, *, title: str = "",
               severity: SeverityLevel = "information", timeout: float | None = None,
               markup: bool = False) -> None:
        """Textual's, but the text is shown as is by default: titles, errors and screens come
        from outside, and a `[` in them read as markup crashes the app or loses text."""
        super().notify(message, title=title, severity=severity, timeout=timeout, markup=markup)

    def _fail(self, err: Exception) -> None:
        msg = f"{err.status} {err.reason or ''}" if isinstance(err, ApiError) else _restart.why(err)
        self.notify(f"❌ {msg}"[:300], severity="error")

    def _creds(self, sid: str) -> Credentials:
        """Credentials of the account *sid* belongs to."""
        return (self.account_of.get(sid) or self.accounts[0]).creds()

    @work(thread=True, exclusive=True, group="accounts")
    def refresh_accounts(self) -> None:
        assert self.find_accounts is not None
        try:
            found = self.find_accounts(self.accounts)
        except (OSError, ValueError, subprocess.SubprocessError) as err:
            self._later(self._fail, err)
            return
        if found and found != self.accounts:
            self.accounts = found
            self._later(self.action_refresh)
            self._later(self.refresh_quotas)

    @work(thread=True, exclusive=True, group="quota")
    def refresh_quotas(self) -> None:
        """Read every account's quota. A failure shows in the account's line, no popup."""
        for acct in list(self.accounts):
            try:
                quota = _quota.fetch(self.http, acct.creds())
            except (ApiError, httpx.HTTPError, OSError, ValueError, KeyError,
                    subprocess.SubprocessError) as err:
                msg = (f"{err.status} {err.reason or ''}".strip() if isinstance(err, ApiError)
                       else str(err) or type(err).__name__)
                quota = _quota.failed(self.quotas.get(acct.uuid), msg)
            self.quotas[acct.uuid] = quota
            self._later(self._show_quotas)

    def _show_quotas(self) -> None:
        several = len(self.accounts) > 1
        self.query_one("#quota", Static).update(_quota.render(
            [(a.label if several else "", self.quotas[a.uuid]) for a in self.accounts
             if a.uuid in self.quotas]))

    @work(thread=True, exclusive=True, group="list")
    def action_refresh(self) -> None:
        """List every account's sessions. An account that fails is said once (until its
        error changes); the others still list."""
        raw: list[Json] = []
        owners: dict[str, Account] = {}
        several = len(self.accounts) > 1
        listed = 0
        for acct in list(self.accounts):
            try:
                mine = _api.list_sessions(self.http, acct.creds())
            except (ApiError, httpx.HTTPError, OSError, ValueError, KeyError,
                    subprocess.SubprocessError) as err:
                msg = (f"{err.status} {err.reason or ''}" if isinstance(err, ApiError)
                       else str(err) or type(err).__name__)
                if self.account_errors.get(acct.uuid) != msg:
                    self.account_errors[acct.uuid] = msg
                    who = f"{acct.label} ({acct.where}): " if acct.uuid else ""
                    self._later(self._fail, RuntimeError(f"{who}{msg}"))
                continue
            self.account_errors.pop(acct.uuid, None)
            listed += 1
            for d in mine:
                owners[d["id"]] = acct
                raw.append({**d, "x_account": acct.label if several else "",
                            "x_host": self._host_of(d["id"])})
        if not listed:
            return
        self.account_of = owners
        live = select_sessions(raw, asking=self._asking(raw))
        self._later(self._show_rows, select_sessions(raw, show_archived=True)
                    if self.show_archived else live)
        self._later(self._sweep, [r for r in live if r.stopped])

    def _host_of(self, sid: str) -> str:
        """The host *sid* runs on (its pane in the last census), else last ran on."""
        if pane := self.panes.get(sid):
            return pane.host
        origin = self.restarter.origins.get(sid) if self.restarter is not None else None
        return origin.host if origin else ""

    def _asking(self, raw: list[Json]) -> set[str]:
        """Ids of the sessions in a `MAY_ASK` bucket that ask you something (`asks_you`).
        Reads a session's events only when it has new ones since the previous poll."""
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
            except (ApiError, httpx.HTTPError):
                return False  # retried next poll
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

    def _show_rows(self, rows: list[SessionRow]) -> None:
        rows = [r for r in rows if not r.stopped or self._typing_to(r.id)]
        if not self.show_archived:
            rows = [_unattached.row(u, v) for u in self.unattached.values()
                    if not ((v := self.views.get(u.id)) and v.gone)] + rows
            rows = _lanes.by_activity([r for lane in self.lanes for r in lane.rows()] + rows,
                                      self.lane_seen)
            rows.sort(key=lambda r: r.state != NEEDS_YOU)  # stable: each part keeps its order
        t = self.query_one("#sessions", DataTable)
        same_order = [r.id for r in rows] == [r.id for r in self.rows] and t.row_count
        self.rows = rows
        if same_order:  # the usual poll: rewrite cells in place, the cursor stays put
            for r in rows:
                for col, value in zip(t.columns, self._cells(r), strict=True):
                    t.update_cell(r.id, col, value, update_width=True)
        else:
            # Follow the session under the cursor, not self.current: a key press may have
            # moved the cursor while its RowHighlighted is still queued.
            keep = (t.coordinate_to_cell_key(t.cursor_coordinate).row_key.value
                    if t.row_count else self.current)
            t.clear()
            for r in rows:
                t.add_row(*self._cells(r), key=r.id, height=2)
            ids = [r.id for r in rows]
            if keep in ids:
                t.move_cursor(row=ids.index(keep))
        self.sub_title = f"{len(rows)} {'archived' if self.show_archived else 'live'} sessions"
        self._show_info()

    def _cells(self, r: SessionRow) -> tuple[str | Text, ...]:
        """A row's cells, two lines each: a narrow list leaves its width to the transcript."""
        # Text: DataTable reads a str as markup
        what = " · ".join(x for x in (r.harness, r.where) if x)
        return (self._mark(r),
                Text.assemble(r.title[:40].replace("\n", " "), "\n", (what[:40], "dim")),
                Text.assemble(age(r.last_event_at), "\n", (age(r.created_at), "dim")))

    def _mark(self, r: SessionRow) -> str:
        return "📦" if r.archived else "⚪" if r.stopped else r.state

    def _typing_to(self, sid: str) -> bool:
        """The message box has the focus, for *sid*: were its row to go, the keys being
        typed would reach another session, or act on the list."""
        return sid == self.current and isinstance(self.focused, MessageBox)

    def _sweep(self, stopped: list[SessionRow]) -> None:
        """Archive the disconnected sessions (*stopped*, all of them) that no process runs.
        Their hosts are asked first: a lost network disconnects live sessions too."""
        ids = {r.id for r in stopped}
        self.diagnoses = {k: v for k, v in self.diagnoses.items() if k in ids}
        now = datetime.now()
        for r in stopped:
            if (self.restarter is None or r.id in self.diagnosing or r.id in self.starting
                    or self._typing_to(r.id)):
                continue
            at = self.started.get(r.id)
            if at is not None and (now - at).total_seconds() < START_GRACE:
                continue
            diag = self.diagnoses.get(r.id)
            if diag is None or (now - diag.at).total_seconds() > DIAGNOSE_EVERY:
                self.diagnosing.add(r.id)
                self._archive_if_gone(r)

    def _row(self, sid: str | None) -> SessionRow | None:
        return next((r for r in self.rows if r.id == sid), None)

    def _show_info(self) -> None:
        r = self._row(self.current)
        info = self.query_one("#info", Static)
        self._show_meter(r)
        if r is None:
            info.update("")
            return
        status = r.worker_status or "?"
        acct = self.account_of.get(r.id)
        whose = f"{acct.label} on {acct.where}  " if acct and len(self.accounts) > 1 else ""
        info.update(Text.assemble((f"{self._mark(r)} {r.title}", "bold"), f"  {r.id}  {status}  ",
                                  (whose, "dim"), (r.summary, "italic")))

    def _show_meter(self, r: SessionRow | None) -> None:
        self.query_one("#meter", Static).update(Text(footer(r) if r is not None else ""))

    @work(thread=True, group="diagnose")
    def _archive_if_gone(self, r: SessionRow) -> None:
        assert self.restarter is not None
        diag, archived = _diagnose.diagnose(self.restarter, r.id), False
        try:
            if diag.gone:  # still disconnected? the answer may have taken a minute
                creds = self._creds(r.id)
                now = _api.get_session(self.http, creds, r.id)
                if now.get("connection_status") != "connected" and r.id not in self.starting:
                    _api.archive_session(self.http, creds, r.id)
                    archived = True
        except (ApiError, httpx.HTTPError, OSError, ValueError, KeyError,
                subprocess.SubprocessError) as err:
            self._later(self._fail, err)
        self._later(self._swept, r, diag, archived)

    def _swept(self, r: SessionRow, diag: _diagnose.Diagnosis, archived: bool) -> None:
        said = self.diagnoses.get(r.id)
        self.diagnosing.discard(r.id)
        self.diagnoses[r.id] = diag
        if archived:
            self.notify(f"📦 {r.title} archived, disconnected: {diag.headline}"[:300])
            if self.show_archived:
                self.action_refresh()
        elif diag.alive and not diag.gone and (said is None or said.icon != diag.icon):
            self.notify(f"{r.title} not archived: {diag.headline}"[:400], severity="warning")

    def action_page(self, direction: int) -> None:
        """PageUp / PageDown: scroll the transcript, wherever the focus is. Dialogs keep
        their own keys. Not animated: a key press during an animation would count from
        the position reached so far, and a held key would lose pages."""
        if self.screen is not self.screen_stack[0]:
            raise SkipAction
        log = self.query_one("#log", RichLog)
        if direction < 0:
            log.scroll_page_up(animate=False)
        else:
            log.scroll_page_down(animate=False)

    def _open(self, sid: str) -> None:
        """Show *sid*'s transcript from scratch (its pane's screen when it has none)."""
        self.last_seq = 0
        self.tools.clear()
        self.pending.clear()
        self._show_pending()
        log = self.query_one("#log", Transcript)
        log.clear()
        log.following = True
        if sid in self.unattached:
            if (v := self.views.get(sid)) is not None:
                self._show_view(sid, v)
            self._look(sid)
            return
        if lane := self._lane_of(sid):
            self._read_lane(lane, sid)
            return
        self.load_events(sid, self.history, fill=True)

    @on(DataTable.RowHighlighted, "#sessions")
    def highlighted(self, ev: DataTable.RowHighlighted) -> None:
        if ev.cursor_row != ev.data_table.cursor_row:
            return  # stale: the cursor moved again (e.g. list rebuilt) before we got here
        sid = ev.row_key.value
        if sid and sid != self.current:
            try:
                self._switch(sid)
                self._open(sid)
                self._show_info()
            except NoMatches:  # the app is closing, its widgets are being removed
                pass

    def _switch(self, sid: str | None) -> None:
        """Make *sid* current: the message box keeps each session's unsent draft."""
        box = self.query_one("#msg", MessageBox)
        if self.current is not None:
            if box.text:
                self.drafts[self.current] = box.text
            else:
                self.drafts.pop(self.current, None)
        self.current = sid
        self._show_outbox()
        box.load_text(self.drafts.get(sid, "") if sid is not None else "")
        box.move_cursor(box.document.end)

    @work(thread=True, exclusive=True, group="events")
    def load_events(self, sid: str, limit: int, fill: bool = False) -> None:
        evs: list[Json] = []
        cursor: str | None = None
        try:
            for _ in range(FILL_PAGES if fill else 1):
                page, cursor = _api.events_page(self.http, self._creds(sid), sid, limit, "desc",
                                                cursor)
                evs += page
                tools: dict[str, str] = {}
                shown = sum(len(render_event(e, tools)) for e in sorted(evs, key=seq))
                if cursor is None or shown >= FILL_ENTRIES:
                    break
        except (ApiError, httpx.HTTPError) as err:
            self._later(self._fail, err)
            return
        self._later(self._append, sid, evs)

    def _append(self, sid: str, events: list[dict[str, Any]]) -> None:
        if sid != self.current:  # the user moved on while we fetched
            return
        log = self.query_one("#log", Transcript)
        follow = log.following
        for ev in sorted(events, key=seq):
            if seq(ev) <= self.last_seq:
                continue
            self.last_seq = seq(ev)
            track_permission(self.pending, ev)
            for entry in render_event(ev, self.tools):
                if entry.kind in ("prompt", "you"):
                    self._arrived(sid, entry.text)
                if entry.kind not in ATTACHED and log.lines:
                    log.write(Text(""), scroll_end=follow)
                log.write(render_entry(entry), scroll_end=follow)
        self._show_pending()

    def _arrived(self, sid: str, text: str) -> None:
        """The transcript now shows *text*: it leaves *sid*'s outbox."""
        sent = self.outbox.get(sid, [])
        key = " ".join(text.split())
        for i, t in enumerate(sent):
            if " ".join(t.split()) == key:
                del sent[i]
                self._show_outbox()
                return

    def _show_outbox(self) -> None:
        """What was sent to the current session but its transcript does not show yet:
        the API gets a typed prompt seconds after Enter."""
        w = self.query_one("#outbox", Static)
        sent = self.outbox.get(self.current or "", [])
        w.display = bool(sent)
        if sent:
            w.update(Text("\n".join(f"⌨️  {t}  ⏳" for t in sent), style="italic"))

    def _look(self, sid: str) -> None:
        if sid not in self.looking:
            self.looking.add(sid)
            self._look_at(sid)

    @work(thread=True, group="look")
    def _look_at(self, sid: str) -> None:
        try:
            u = self.unattached.get(sid)
            if u is None or self.restarter is None:
                return
            view = _unattached.look(self.restarter, u)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as err:
            why = _restart.why(err)
            if sid == self.current and self.look_errors.get(sid) != why:  # said once
                self._later(self._fail, RuntimeError(f"{u.pane if u else sid}: {why}"))
            self.look_errors[sid] = why
            return
        finally:
            self.looked[sid] = datetime.now()
            self.looking.discard(sid)
        self.look_errors.pop(sid, None)
        self._later(self._show_view, sid, view)

    def _show_view(self, sid: str, view: _unattached.View) -> None:
        """Keep what the pane of *sid* shows; draw it when *sid* is the current session."""
        old, self.views[sid] = self.views.get(sid), view
        if sid != self.current:
            return
        log = self.query_one("#log", Transcript)
        if old is None or old.screen != view.screen or not log.lines:
            follow, y = log.following, log.scroll_y
            log.clear()
            for line in view.screen.splitlines():
                # without the right border of a box or split: it would only make lines wrap
                log.write(Text(re.sub(r"\s+│\s*$", "", line)), scroll_end=follow)
            if not follow:  # the reader scrolled up: the redraw leaves them there
                log.scroll_to(y=y, animate=False)
                log.following = False
        self._show_pending()

    @work(thread=True, group="send")
    def _press(self, sid: str, key: str) -> None:
        """Press *key* in the pane of *sid*, if it still shows the dialog you see here."""
        u, seen = self.unattached.get(sid), self.views.get(sid)
        if u is None or seen is None or self.restarter is None:
            return
        try:
            view = _unattached.look(self.restarter, u, seen, key)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as err:
            self._later(self._fail, err)
            return
        if view.alive and not view.pressed:
            self._later(self.notify, "❌ nothing pressed: its pane shows something else now")
        self._later(self._show_view, sid, view)
        self._later(self.action_refresh)

    def _dialog(self) -> _unattached.View | None:
        """The view of the current session when it is an unattached one with an open dialog."""
        view = self.views.get(self.current or "")
        return view if view is not None and view.dialog and self.current in self.unattached else None

    def _lane_of(self, sid: str) -> _lanes.Lane | None:
        """The lane that serves *sid*, None for a Claude session."""
        return next((l for l in self.lanes if sid in l.targets), None)

    @work(thread=True, exclusive=True, group="activity")
    def refresh_activity(self) -> None:
        """When each lane session was last active and whether it asks you something; the list
        is ordered again if that changed."""
        self._later(self._found_activity, _lanes.look(self.lanes, dict(self.lane_seen)))

    def _found_activity(self, seen: dict[str, _lanes.Seen]) -> None:
        if seen != self.lane_seen:
            self.lane_seen = seen
            self.action_refresh()

    @work(thread=True, group="events")
    def _read_lane(self, lane: _lanes.Lane, sid: str) -> None:
        """Show *sid*'s transcript from the file its harness writes, whole each time: the
        file is tailed, not paged, so a redraw costs one read and never misses a line."""
        try:
            entries = lane.read(sid)
        except (OSError, ValueError, subprocess.SubprocessError) as err:
            self._later(self._fail, err)
            return
        self._later(self._show_entries, sid, entries)

    def _show_entries(self, sid: str, entries: list[Entry]) -> None:
        if sid != self.current:
            return
        log = self.query_one("#log", Transcript)
        follow = log.following
        if not entries:
            return
        log.clear()
        for entry in entries:
            log.write(render_entry(entry), scroll_end=follow)
        self._show_pending()
        for entry in entries:  # the transcript now shows what was sent: it leaves the outbox
            if entry.kind == "you":
                self._arrived(sid, entry.text)

    def _only_attached(self) -> bool:
        """Whether the current session is on Remote Control; says so when it is not."""
        if (lane := self._lane_of(self.current or "")) is not None:
            self.notify(f"{lane.kind} session: this key is for Claude sessions only",
                        severity="warning")
            return False
        if self.current not in self.unattached:
            return True
        self.notify("not on Remote Control: do this in its tmux pane "
                    f"({self.unattached[self.current].pane})", severity="warning")
        return False

    def _first_pending(self) -> Permission | None:
        return next(iter(self.pending.values()), None)

    def _show_pending(self) -> None:
        w = self.query_one("#pending", Static)
        perm = self._first_pending()
        w.display = perm is not None
        if (view := self._dialog()) is not None:
            w.display = True
            w.update(Text.assemble(("✋ its pane asks (below): ", "bold"), "   ".join(
                f"{n}. {label.split('  ')[0]}" for n, label in view.choices.items()),
                ("   y = 1 when it is Yes · n = Esc · or send an option's number", "bold")))
            return
        if perm is None:
            return
        more = f"  (+{len(self.pending) - 1} more)" if len(self.pending) > 1 else ""
        if perm.is_question:
            w.update(Text.assemble(("❓ asks: ", "bold"), perm.describe(),
                                   ("   y answer · n dismiss" + more, "bold")))
        else:
            w.update(Text.assemble((f"✋ {perm.tool_name}: ", "bold"), perm.describe(),
                                   ("   y allow · n deny" + more, "bold")))

    def poll(self) -> None:
        self.action_refresh()
        for sid in self.unattached:
            at = self.looked.get(sid)
            if sid == self.current or at is None \
                    or (datetime.now() - at).total_seconds() > LOOK_EVERY:
                self._look(sid)
        if self.current in self.unattached:
            return
        if self.current and (lane := self._lane_of(self.current)) is not None:
            self._read_lane(lane, self.current)
            return
        if self.current:
            self.load_events(self.current, POLL_EVENTS)

    # --- actions ------------------------------------------------------------------

    @on(MessageBox.Submitted, "#msg")
    def submit(self, ev: MessageBox.Submitted) -> None:
        text = ev.value.strip()
        if not text or not self.current:
            return
        if (view := self._dialog()) is not None:
            if text in view.choices:
                ev.box.clear()
                self._press(self.current, text)
            else:  # typed into the dialog, its keys would pick options
                self.notify("❌ not sent: its pane asks something; send the number of an "
                            "option", severity="error")
            return
        ev.box.clear()
        self.drafts.pop(self.current, None)
        self.outbox.setdefault(self.current, []).append(text)
        self._show_outbox()
        self.send(self.current, text)

    @work(thread=True, exclusive=True, group="panes")
    def refresh_panes(self) -> None:
        """The census; then accounts again, since it may know new hosts."""
        self._load_panes()
        if self.find_accounts is not None:
            self._later(self.refresh_accounts)

    def _load_panes(self) -> None:
        assert self.find_panes is not None
        try:
            self.panes = self.find_panes()
        except (OSError, ValueError, subprocess.SubprocessError) as err:
            self._later(self._fail, err)
            return
        if self.restarter is not None:
            self._later(self._found_unattached, dict(self.restarter.unattached))

    def _found_unattached(self, found: dict[str, _unattached.Unattached]) -> None:
        self.unattached = found
        self.views = {k: v for k, v in self.views.items() if k in found and not v.gone}
        for lane in self.lanes:  # the same census: what each other harness runs
            lane.feed(self.restarter.last_cards if self.restarter else [])
        if self.lanes:
            self.refresh_activity()
        if found or self.lanes:
            self.poll()

    @work(thread=True, group="send")
    def send(self, sid: str, text: str) -> None:
        if (lane := self._lane_of(sid)) is not None:
            self._send_lane(lane, sid, text)
            return
        if self.find_panes is not None:
            self._type(sid, text)
            return
        if text.startswith("/"):  # the API lane hands it to the model as plain text
            self._later(self._unsent, sid, text, "a slash command runs only when typed "
                        "into its pane (--send-via tmux)")
            return
        try:
            _api.send_user_message(self.http, self._creds(sid), sid, text,
                                   client_platform=self.platform)
        except (ApiError, httpx.HTTPError) as err:
            self._later(self._fail, err)
            self._later(self._drop_sent, sid, text)
            return
        self._later(self._poll_soon, sid)

    def _type(self, sid: str, text: str) -> None:
        """Type *text* into *sid*'s tmux pane; never falls back to the API. A session the
        last census did not map triggers a new one before giving up."""
        u = self.unattached.get(sid)
        if u is not None and self.restarter is not None:
            try:  # a dialog may have opened since the last look: its keys would pick options
                view = _unattached.look(self.restarter, u)
            except (OSError, ValueError, TypeError, subprocess.SubprocessError) as err:
                self._later(self._unsent, sid, text, f"{u.pane}: {_restart.why(err)}")
                return
            self._later(self._show_view, sid, view)
            if view.dialog or not view.alive:
                self._later(self._unsent, sid, text, "its pane asks something now" if view.alive
                            else "it ended")
                return
        elif sid not in self.panes:
            self._load_panes()
        pane = u.pane if u is not None else self.panes.get(sid)
        if pane is None:
            self._later(self._unsent, sid, text, "no tmux pane known for this session")
            return
        try:
            dialog = self.typer(pane, text)
        except _bridge.NoAnswer as err:
            self._later(self._unsent, sid, text, f"{err}. It may have been typed: look at its "
                        "transcript or screen before you send it again", "❔ not known if sent")
            return
        except (OSError, subprocess.SubprocessError) as err:
            self._later(self._unsent, sid, text, f"tmux {pane}: {_restart.why(err)}")
            return
        if u is not None:
            self._later(self._drop_sent, sid, text)
            self._later(self._look, sid)
            return
        if text.startswith("/"):  # a local command (/cost, /context) never shows as sent
            self._later(self._drop_sent, sid, text)
        if isinstance(dialog, str) and dialog.strip():
            self._later(self._show_dialog, text, dialog)
        self._later(self._poll_soon, sid)

    @work(thread=True, group="send")
    def _send_lane(self, lane: _lanes.Lane, sid: str, text: str) -> None:
        """Send *text* to *sid* over its harness's own channel; a failure gives the text
        back to the draft, as a send that fails on any lane does."""
        try:
            lane.send(sid, text)
        except (OSError, ValueError, LookupError, subprocess.SubprocessError) as err:
            detail = getattr(err, "stderr", None) or str(err)
            self._later(self._unsent, sid, text, f"{lane.kind}: {detail.strip()}")
            return
        self._later(self._poll_soon, sid)

    def _show_dialog(self, command: str, screen: str) -> None:
        """What the dialog *command* opened in the pane showed, before it was closed."""
        lines = [ln.rstrip() for ln in screen.splitlines() if ln.strip()]
        self.notify("\n".join(lines[-DIALOG_LINES:]), title=f"{command.split()[0]} (closed)",
                    timeout=30)

    def _poll_soon(self, sid: str) -> None:
        """Read *sid*'s transcript a few times soon after a send, not only at the next
        poll: the prompt reaches the API a second or a few after it was typed."""
        def again() -> None:
            if self.current == sid and (lane := self._lane_of(sid)) is not None:
                self._read_lane(lane, sid)
            elif self.current == sid:
                self.load_events(sid, POLL_EVENTS)
        for delay in SENT_POLLS:
            if delay:
                self.set_timer(delay, again)
            else:  # a 0 s Textual timer still pending at exit raises ZeroDivisionError
                again()

    def _drop_sent(self, sid: str, text: str) -> None:
        sent = self.outbox.get(sid, [])
        if text in sent:
            sent.remove(text)
            self._show_outbox()

    def _unsent(self, sid: str, text: str, why: str, what: str = "❌ not sent") -> None:
        """Not sent: say why and give the text back to *sid*'s draft, unless you typed
        anew there."""
        self.notify(f"{what}: {why}"[:300], severity="error")
        self._drop_sent(sid, text)
        if sid != self.current:
            self.drafts.setdefault(sid, text)
            return
        box = self.query_one("#msg", MessageBox)
        if not box.text:
            box.load_text(text)

    @work(thread=True, group="send")
    def action_interrupt(self) -> None:
        sid = self.current
        if not sid:
            return
        if sid in self.unattached:
            if self._dialog() is None:  # on a dialog Escape means no: that is `n`
                self._later(self._press, sid, "Escape")
            return
        if (lane := self._lane_of(sid)) is not None:
            self.notify(f"{lane.kind} session: no interrupt over this lane", severity="warning")
            return
        try:
            _api.send_control_request(self.http, self._creds(sid), sid, {"subtype": "interrupt"},
                                      client_platform=self.platform)
        except (ApiError, httpx.HTTPError) as err:
            self._later(self._fail, err)
            return
        self._later(self.notify, "⏹ interrupt sent")

    def action_allow(self) -> None:
        if self._lane_of(self.current or "") is not None:
            self._only_attached()  # says why
            return
        if (view := self._dialog()) is not None and self.current is not None:
            if view.choices.get("1", "").startswith("Yes"):
                self._press(self.current, "1")
            else:
                self.notify("option 1 is not Yes: send the number of the one you want",
                            severity="warning")
            return
        sid, perm = self.current, self._first_pending()
        if sid is None or perm is None:
            return
        if not perm.is_question:
            self._answer(sid, perm, allow(perm))
            return

        def answered(answers: dict[str, str] | None) -> None:
            if answers is not None:
                self._answer(sid, perm, allow(perm, answers))

        self.push_screen(AskScreen(perm.questions), answered)

    def action_deny(self) -> None:
        if self._lane_of(self.current or "") is not None:
            self._only_attached()  # says why
            return
        if self._dialog() is not None and self.current is not None:
            self._press(self.current, "Escape")
            return
        sid, perm = self.current, self._first_pending()
        if sid is None or perm is None:
            return

        def answered(reason: str | None) -> None:
            if reason is not None:
                self._answer(sid, perm, deny(perm, reason.strip()))

        self.push_screen(Prompt(f"deny {perm.tool_name}: reason for Claude (optional)"),
                         answered)

    def _answer(self, sid: str, perm: Permission, response: dict[str, Any]) -> None:
        self.pending.pop(perm.request_id, None)
        self._show_pending()
        self._send_answer(sid, perm, response)

    @work(thread=True, group="send")
    def _send_answer(self, sid: str, perm: Permission, response: dict[str, Any]) -> None:
        try:
            _api.send_control_response(self.http, self._creds(sid), sid, perm.request_id, response,
                                       client_platform=self.platform)
        except (ApiError, httpx.HTTPError) as err:
            self._later(self._fail, err)
            return
        self._later(self.load_events, sid, POLL_EVENTS)

    def action_toggle_archived(self) -> None:
        self.show_archived = not self.show_archived
        self._switch(None)
        self.pending.clear()
        self._show_pending()
        self.query_one("#log", RichLog).clear()
        self.action_refresh()

    def action_archive(self) -> None:
        """No confirmation: `s` in the archived view undoes it."""
        r = self._row(self.current)
        if r is None or not self._only_attached():
            return
        if not r.archived:
            self.notify("⏳ ending its Claude Code process, then archiving")
        self._archive(r)

    @work(thread=True, group="send")
    def _archive(self, r: SessionRow) -> None:
        """Archive *r* once its process is gone, or restore it. Archiving alone leaves the
        process running unseen, so a process that may still run keeps its session here."""
        sid, done = r.id, "♻️ restored (archived again if no process runs it: s starts it)"
        try:
            if r.archived:
                _api.unarchive_session(self.http, self._creds(sid), sid)
            else:
                if self.restarter is None:
                    raise _terminate.NotTerminated("no access to the hosts")
                done = f"📦 archived: {_terminate.terminate(self.restarter, sid, r.connected)}"
                _api.archive_session(self.http, self._creds(sid), sid)
        except _terminate.NotTerminated as err:
            self._later(self._not_archived, r.title, str(err))
            return
        except (ApiError, httpx.HTTPError) as err:
            self._later(self._fail, err)
            return
        self._later(self.notify, done)
        self._later(self.action_refresh)

    def _not_archived(self, title: str, why: str) -> None:
        self.notify(f"❌ {title} not archived, its process may still run: {why}"[:300],
                    severity="error")

    def action_rename(self) -> None:
        r = self._row(self.current)
        if r is None or not self._only_attached():
            return

        def answered(title: str | None) -> None:
            if title and title.strip() and title != r.title:
                self._rename(r.id, title.strip())

        self.push_screen(Prompt("new title", r.title), answered)

    @work(thread=True, group="send")
    def _rename(self, sid: str, title: str) -> None:
        try:
            _api.update_session(self.http, self._creds(sid), sid, {"title": title})
        except (ApiError, httpx.HTTPError) as err:
            self._later(self._fail, err)
            return
        self._later(self.action_refresh)

    def action_start(self) -> None:
        """Start the highlighted archived session again: restored, then resumed."""
        r = self._row(self.current)
        if r is not None and self._lane_of(r.id) is not None:
            self._only_attached()  # says why
            return
        if r is None or not r.archived or self.restarter is None or r.id in self.starting:
            return
        self.starting.add(r.id)
        self.notify("⏳ looking for where it ran, then starting it there")
        self._start(r.id, r.title)

    @work(thread=True, group="start")
    def _start(self, sid: str, title: str) -> None:
        assert self.restarter is not None
        where = "the fleet hosts"
        try:
            origin = self.restarter.locate(sid)
            if origin is None:
                hosts = ", ".join(sorted(self.restarter.hosts | {self.restarter.here}))
                self._later(self._started, sid, False,
                            f"❌ not started: no transcript bound to {sid} on {hosts}")
                return
            where = origin.host
            diag = _diagnose.diagnose(self.restarter, sid)
            if diag.alive:  # archived from the phone, say: its process went on
                self._later(self._started, sid, False, f"❌ not started: {diag.headline}")
                return
            _api.unarchive_session(self.http, self._creds(sid), sid)
            name = self.restarter.start(sid, origin, title)
        except (ApiError, httpx.HTTPError, OSError, ValueError, KeyError,
                subprocess.SubprocessError) as err:
            detail = _restart.why(err)
            self._later(self._started, sid, False, f"❌ not started on {where}: {detail}")
            return
        self._later(self._started, sid, True,
                    f"▶️ started at {datetime.now():%H:%M} on {origin.host} in {origin.cwd}, "
                    f"tmux session {name}: listed once it connects (a: back to the live list)")

    def _started(self, sid: str, ok: bool, note: str) -> None:
        """Say how the start went. One that failed after the restore is archived again by
        the next sweep."""
        self.starting.discard(sid)
        self.diagnoses.pop(sid, None)  # ask its host again
        if ok:
            self.started[sid] = datetime.now()
        for acct in self.accounts:  # an account uuid the script names → its label
            if acct.uuid:
                note = note.replace(acct.uuid, f"{acct.label} ({acct.uuid[:8]})")
        self.notify(note[:400], severity="information" if ok else "error")
        self.action_refresh()

    def action_open_web(self) -> None:
        if self.current and self._only_attached():
            webbrowser.open(web_url(self.current))

    def action_focus_input(self) -> None:
        self.query_one("#msg", MessageBox).focus()

    def action_focus_list(self) -> None:
        self.query_one("#sessions", DataTable).focus()

    def action_toggle_keys(self) -> None:
        """F2: hide or show the line of keyboard shortcuts at the bottom."""
        keys = self.screen_stack[0].query_one(Footer)
        keys.display = not keys.display

    def action_toggle_focus(self) -> None:
        """Tab / Shift+Tab: jump between the session list and the message input,
        skipping the transcript. Dialogs keep the normal focus chain."""
        if self.screen is not self.screen_stack[0]:
            self.screen.focus_next()
        elif isinstance(self.focused, MessageBox):
            self.action_focus_list()
        else:
            self.action_focus_input()
