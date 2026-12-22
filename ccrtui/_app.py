"""Textual app: session list on the left, transcript of the highlighted session on the
right, an input box to talk to it (typed into its tmux pane, or over the API). Network
calls and tmux typing run in worker threads."""

from __future__ import annotations

import os
import re
import subprocess
import webbrowser
from collections.abc import Callable
from datetime import datetime
from typing import Any, ClassVar

import httpx
from ccremote import ApiError, Credentials, CredentialsSource, _api, web_url
from rich.console import RenderableType
from rich.markdown import Markdown
from rich.text import Text
from textual import events, on, work
from textual.actions import SkipAction
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.message import Message
from textual.screen import ModalScreen
from textual.selection import Selection
from textual.strip import Strip
from textual.widgets import Button, DataTable, Footer, Input, Label, RichLog, Static, TextArea

from . import _diagnose, _restart, _terminate, _tmux, _unattached
from ._accounts import Account
from ._model import (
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

ASK_EVENTS = 20  # newest events searched for a review_ready session's last message
DIALOG_LINES = 25  # last lines of a closed slash-command dialog shown
SENT_POLLS = (0.0, 1.0, 2.0, 4.0, 8.0)  # seconds after a send to read the transcript again
POLL_EVENTS = 50  # newest events fetched per poll of the open session
# Opening a session reads older pages while its events show fewer than FILL_ENTRIES
# transcript entries: a worker that reconnects often leaves pages of `init` events only
FILL_ENTRIES, FILL_PAGES = 10, 20
DIAGNOSE_EVERY = 60  # seconds a shown ⚪ session's diagnosis stands before its host is asked again
LIST_DIAGNOSE_EVERY = 300  # same, for the ⚪ sessions of the list, whose icon it gives
PANES_EVERY = 300  # seconds between fleet censuses (one takes ~30 s) mapping sessions to panes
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


class Transcript(RichLog):
    """RichLog whose text can be selected with the mouse and copied with Ctrl+C.
    Textual's RichLog renders strips without content offsets and has no
    `get_selection`, so a drag over it selects nothing.

    `following`: new entries scroll into view, until the reader scrolls up and until they
    are back at the end. Kept as a flag, since a panel that grows above or below also
    moves the end away from the view, without the reader having left it."""

    following = True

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
        text = "\n".join(strip.text.rstrip() for strip in self.lines)
        return selection.extract(text), "\n"

    def selection_updated(self, selection: Selection | None) -> None:
        self._line_cache.clear()
        self.refresh()


class MessageBox(TextArea):
    """Message input: wraps and grows with its text; Enter sends, Ctrl+J breaks the line."""

    class Submitted(Message):
        def __init__(self, box: MessageBox, value: str) -> None:
            super().__init__()
            self.box, self.value = box, value

        @property
        def control(self) -> MessageBox:
            return self.box

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            self.post_message(self.Submitted(self, self.text))
        elif event.key == "ctrl+j":
            event.stop()
            event.prevent_default()
            self.insert("\n")
        else:
            await super()._on_key(event)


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
            yield Label(self.question)
            yield Input(self.value, id="answer")

    @on(Input.Submitted)
    def done(self, ev: Input.Submitted) -> None:
        self.dismiss(ev.value)

    def action_cancel(self) -> None:
        self.dismiss(None)


class RemoteSessions(App[None]):
    TITLE = "Claude Remote Control"
    CSS = """
    #sessions { width: auto; max-width: 50%; height: 1fr; }
    #right { width: 1fr; height: 1fr; }
    #info { height: auto; padding: 0 1; background: $boost; }
    #pending { height: auto; padding: 0 1; background: $warning 30%; display: none; }
    #log { height: 1fr; padding: 0 1; }
    #outbox { height: auto; max-height: 30%; padding: 0 1; color: $text-muted; display: none; }
    #msg { height: auto; max-height: 50%; }
    #meter { height: auto; padding: 0 1; color: $text-muted; }
    #stopped { height: 1fr; padding: 1 2; display: none; }
    #stopped-text { height: auto; margin-bottom: 1; }
    Prompt { align: center middle; }
    #dialog { width: 70; height: auto; padding: 1 2; border: thick $accent; background: $surface; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("q", "quit", "Quit"),
        Binding("r", "refresh", "Refresh"),
        Binding("a", "toggle_archived", "Archived"),
        Binding("i", "interrupt", "Interrupt"),
        Binding("e", "rename", "Rename"),
        Binding("x", "archive", "Archive/restore"),
        Binding("o", "open_web", "Open web"),
        Binding("y", "allow", "Allow/answer"),
        Binding("n", "deny", "Deny"),
        Binding("m", "focus_input", "Message"),
        Binding("s", "start", "Start stopped"),
        Binding("escape", "focus_list", "List", show=False),
        Binding("tab", "toggle_focus", "List/message", show=False, priority=True),
        Binding("shift+tab", "toggle_focus", "List/message", show=False, priority=True),
        Binding("pageup", "page(-1)", "Transcript up", show=False, priority=True),
        Binding("pagedown", "page(1)", "Transcript down", show=False, priority=True),
    ]

    def __init__(self, http: httpx.Client, creds: CredentialsSource, interval: float = 5.0,
                 history: int = 100, platform: str = "web_claude_ai",
                 panes: Callable[[], dict[str, _tmux.Pane]] | None = None,
                 typer: Callable[[_tmux.Pane, str], object] = _tmux.type_into,
                 restarter: _restart.Fleet | None = None,
                 accounts: Callable[[list[Account]], list[Account]] | None = None) -> None:
        super().__init__()
        # Every account's sessions are listed; each session is driven with its account's
        # credentials. *creds* serves until *accounts* (discovery, rerun after each census,
        # given the accounts known so far) finds any; without it, *creds* is the only account.
        self.find_accounts = accounts
        self.accounts: list[Account] = [Account("", "", "", "", creds)]
        self.account_of: dict[str, Account] = {}  # session id → its account
        self.account_errors: dict[str, str] = {}  # account uuid → error last shown
        # Starts a stopped session again (`s`, or the button that replaces its transcript)
        self.restarter = restarter
        self.starting: set[str] = set()  # sessions whose start is under way
        self.stopped_view: str | None = None  # stopped session whose start button is shown
        self.start_notes: dict[str, str] = {}  # session → how its last start went
        # Why a ⚪ session is not connected, asked of its host while its panel shows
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
        self.asks: dict[str, tuple[str, bool]] = {}  # review_ready id → (last_event_at, asks_you)

    def compose(self) -> ComposeResult:
        with Horizontal():
            yield DataTable(id="sessions", cursor_type="row", zebra_stripes=True)
            with Vertical(id="right"):
                yield Static(id="info")
                yield Static(id="pending")
                yield Transcript(id="log", wrap=True, markup=False, auto_scroll=True)
                yield Static(id="outbox")
                with Vertical(id="stopped"):
                    yield Static(id="stopped-text")
                    yield Button("▶ Start again (s)", id="start", variant="success")
                yield MessageBox(placeholder="message to the highlighted session "
                                             "(Enter sends, Ctrl+J new line)",
                                 soft_wrap=True, show_line_numbers=False,
                                 highlight_cursor_line=False, id="msg")
                yield Static(id="meter")
        yield Footer()

    def on_mount(self) -> None:
        t = self.query_one("#sessions", DataTable)
        t.add_columns("", "", "title", "age", "idle")
        self.action_refresh()
        if self.find_accounts is not None:
            self.refresh_accounts()
        self.set_interval(self.interval, self.poll)
        if self.find_panes is not None:
            self.refresh_panes()
            self.set_interval(PANES_EVERY, self.refresh_panes)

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


    def copy_to_clipboard(self, text: str) -> None:
        """OSC 52 (Textual's way: reaches a terminal that honours it, through tmux with
        `set-clipboard on`), and the desktop clipboard when there is one, which does not
        depend on the terminal: VTE terminals (GNOME Terminal) ignore OSC 52."""
        super().copy_to_clipboard(text)
        desktop = self.desktop_clipboard(text)
        self.notify(f"📋 copied {len(text)} characters" + ("" if desktop else " (OSC 52 only)"))

    def _fail(self, err: Exception) -> None:
        msg = f"{err.status} {err.reason or ''}" if isinstance(err, ApiError) else str(err)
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
        self._later(self._show_rows, select_sessions(raw, self.show_archived, self._asking(raw)))

    def _host_of(self, sid: str) -> str:
        """The host *sid* runs on (its pane in the last census), else last ran on."""
        if pane := self.panes.get(sid):
            return pane.host
        origin = self.restarter.origins.get(sid) if self.restarter is not None else None
        return origin.host if origin else ""

    def _asking(self, raw: list[Json]) -> set[str]:
        """Ids of the review_ready sessions that ask you something (`asks_you`). Reads a
        session's last message only when it has new events since the previous poll."""
        out = set()
        for d in raw:
            if d.get("status_bucket") != "review_ready" or d.get("status") == "archived":
                continue
            sid, at = d["id"], d.get("last_event_at") or ""
            if self.asks.get(sid, ("", False))[0] != at or not at:
                pts = (d.get("external_metadata") or {}).get("post_turn_summary") or {}
                try:
                    evs = _api.list_events(self.http, self._creds(sid), sid, limit=ASK_EVENTS,
                                           order="desc")
                except (ApiError, httpx.HTTPError):
                    continue  # retried next poll
                self.asks[sid] = (at, asks_you(last_assistant_text(evs), pts.get("needs_action"),
                                               d.get("status_line")))
            if self.asks[sid][1]:
                out.add(sid)
        return out

    def _show_rows(self, rows: list[SessionRow]) -> None:
        if not self.show_archived:  # first: claude.ai and the phone do not show them
            rows = [_unattached.row(u, v) for u in self.unattached.values()
                    if not ((v := self.views.get(u.id)) and v.gone)] + rows
        for r in rows:
            if r.stopped:
                self._diagnose_if_old(r.id, LIST_DIAGNOSE_EVERY)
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
                t.add_row(*self._cells(r), key=r.id)
            ids = [r.id for r in rows]
            if keep in ids:
                t.move_cursor(row=ids.index(keep))
        self.sub_title = f"{len(rows)} {'archived' if self.show_archived else 'live'} sessions"
        self._show_info()

    def _cells(self, r: SessionRow) -> tuple[str, ...]:
        return (self._mark(r), r.where, r.title[:40], age(r.created_at), age(r.last_event_at))

    def _mark(self, r: SessionRow) -> str:
        """One icon: 📦 archived; a connected session's state; a ⚪ one's diagnosis (🔑
        login required, 🟡 alive, 💀 killed, 🔄 rebooted, ⏹ exited, 🔌 host down, ❔), ⚪
        until its host has answered."""
        if r.archived:
            return "📦"
        if r.connected:
            return r.state
        diag = self.diagnoses.get(r.id)
        return diag.icon if diag is not None else "⚪"

    def _diagnose_if_old(self, sid: str, every: float) -> None:
        """Ask *sid*'s host why it is ⚪, unless it was asked less than *every* s ago."""
        diag = self.diagnoses.get(sid)
        if self.restarter is None or sid in self.diagnosing or sid in self.starting:
            return
        if diag is None or (datetime.now() - diag.at).total_seconds() > every:
            self.diagnosing.add(sid)
            self._ask_host(sid)

    def _row(self, sid: str | None) -> SessionRow | None:
        return next((r for r in self.rows if r.id == sid), None)

    def _show_info(self) -> None:
        r = self._row(self.current)
        info = self.query_one("#info", Static)
        self._show_mode(r)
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

    def _show_mode(self, r: SessionRow | None) -> None:
        """A stopped session shows no transcript and no message box, but a button to start
        it again. When the session runs again, its transcript is read anew."""
        stopped = r is not None and r.stopped
        shown, self.stopped_view = self.stopped_view, (r.id if r is not None and stopped
                                                       else None)
        self.query_one("#stopped", Vertical).display = stopped
        self.query_one("#log", RichLog).display = not stopped
        box = self.query_one("#msg", MessageBox)
        box.display = not stopped
        if r is None:
            return
        if not stopped:
            if shown == r.id:  # it was stopped, it runs again
                self._open(r.id)
            return
        if self.focused is box:
            self.action_focus_list()
        starting = r.id in self.starting
        why = ("" if self.restarter is not None else
               "\nNo fleet census in this TUI: start it where it ran.")
        self._diagnose_if_old(r.id, DIAGNOSE_EVERY)
        diag = self.diagnoses.get(r.id)
        if diag is not None:
            found = Text(f"\n\n🔎 {diag.text()}\n(asked {diag.at:%H:%M:%S})")
        elif r.id in self.diagnosing:
            found = Text("\n\n🔎 asking the host it ran on why…", style="italic")
        else:
            found = Text("")
        alive = diag is not None and diag.alive
        self.query_one("#stopped-text", Static).update(Text.assemble(
            ("⚪ disconnected", "bold"), ": no Claude Code process is connected to claude.ai "
            "for this session, so nothing reads what you send. Start again resumes its "
            "conversation (claude --resume) in a new tmux session, on the host and in the "
            "directory it ran in.", (why, "italic"), found,
            ("\n\n" + self.start_notes[r.id]) if r.id in self.start_notes else ""))
        button = self.query_one("#start", Button)
        button.label = ("⏳ starting…" if starting else
                        f"{diag.icon} still running there: not started" if diag and alive else "▶ Start again (s)")
        button.disabled = starting or alive or self.restarter is None

    @work(thread=True, group="diagnose")
    def _ask_host(self, sid: str) -> None:
        assert self.restarter is not None
        diag = _diagnose.diagnose(self.restarter, sid)
        self._later(self._diagnosed, sid, diag)

    def _diagnosed(self, sid: str, diag: _diagnose.Diagnosis) -> None:
        self.diagnosing.discard(sid)
        self.diagnoses[sid] = diag
        if (r := self._row(sid)) is not None:
            t = self.query_one("#sessions", DataTable)
            try:
                t.update_cell(sid, next(iter(t.columns)), self._mark(r))
            except KeyError:  # not listed any more
                pass
        if sid == self.current:
            self._show_mode(r)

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
        r = self._row(sid)
        if r is None or not r.stopped:
            self.load_events(sid, self.history, fill=True)

    @on(DataTable.RowHighlighted, "#sessions")
    def highlighted(self, ev: DataTable.RowHighlighted) -> None:
        if ev.cursor_row != ev.data_table.cursor_row:
            return  # stale: the cursor moved again (e.g. list rebuilt) before we got here
        sid = ev.row_key.value
        if sid and sid != self.current:
            self._switch(sid)
            self._open(sid)
            self._show_info()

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
            why = (getattr(err, "stderr", None) or str(err)).strip()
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
            self._later(self._fail, RuntimeError((getattr(err, "stderr", None) or str(err)).strip()))
            return
        if view.alive and not view.pressed:
            self._later(self.notify, "❌ nothing pressed: its pane shows something else now")
        self._later(self._show_view, sid, view)
        self._later(self.action_refresh)

    def _dialog(self) -> _unattached.View | None:
        """The view of the current session when it is an unattached one with an open dialog."""
        view = self.views.get(self.current or "")
        return view if view is not None and view.dialog and self.current in self.unattached else None

    def _only_attached(self) -> bool:
        """Whether the current session is on Remote Control; says so when it is not."""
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
        if self.current and self.stopped_view != self.current:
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
        if found:
            self.poll()

    @work(thread=True, group="send")
    def send(self, sid: str, text: str) -> None:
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
                self._later(self._unsent, sid, text, str(err))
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
        except (OSError, subprocess.SubprocessError) as err:
            detail = getattr(err, "stderr", None) or str(err)
            self._later(self._unsent, sid, text, f"tmux {pane}: {detail.strip()}")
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

    def _show_dialog(self, command: str, screen: str) -> None:
        """What the dialog *command* opened in the pane showed, before it was closed."""
        lines = [ln.rstrip() for ln in screen.splitlines() if ln.strip()]
        self.notify("\n".join(lines[-DIALOG_LINES:]), title=f"{command.split()[0]} (closed)",
                    timeout=30)

    def _poll_soon(self, sid: str) -> None:
        """Read *sid*'s transcript a few times soon after a send, not only at the next
        poll: the prompt reaches the API a second or a few after it was typed."""
        def again() -> None:
            if self.current == sid and self.stopped_view != sid:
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

    def _unsent(self, sid: str, text: str, why: str) -> None:
        """Not sent: say why and give the text back to *sid*'s draft, unless you typed
        anew there."""
        self.notify(f"❌ not sent: {why}"[:300], severity="error")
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
        try:
            _api.send_control_request(self.http, self._creds(sid), sid, {"subtype": "interrupt"},
                                      client_platform=self.platform)
        except (ApiError, httpx.HTTPError) as err:
            self._later(self._fail, err)
            return
        self._later(self.notify, "⏹ interrupt sent")

    def action_allow(self) -> None:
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
        """No confirmation: `x` in the archived view, then `s`, undoes it."""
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
        sid, done = r.id, "♻️ restored"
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

    @on(Button.Pressed, "#start")
    def start_pressed(self) -> None:
        self.action_start()

    def action_start(self) -> None:
        r = self._row(self.current)
        if r is None or not r.stopped or self.restarter is None or r.id in self.starting:
            return
        if (diag := self.diagnoses.get(r.id)) is not None and diag.alive:
            self.notify("🟡 not started: a Claude Code process still runs it; reconnect it "
                        "in its pane", severity="warning")
            return
        self.starting.add(r.id)
        self._show_mode(r)
        self._start(r.id, r.title)

    @work(thread=True, group="start")
    def _start(self, sid: str, title: str) -> None:
        assert self.restarter is not None
        if sid not in self.restarter.origins:
            self._later(self.notify, "🔎 looking on the fleet hosts for where it ran…")
        where = "the fleet hosts"
        try:
            origin = self.restarter.locate(sid)
            if origin is None:
                hosts = ", ".join(sorted(self.restarter.hosts | {self.restarter.here}))
                self._later(self._started, sid, False,
                            f"❌ not started: no transcript bound to {sid} on {hosts}")
                return
            where = origin.host
            name = self.restarter.start(sid, origin, title)
        except (OSError, ValueError, subprocess.SubprocessError) as err:
            detail = (getattr(err, "stderr", None) or str(err)).strip()
            self._later(self._started, sid, False, f"❌ not started on {where}: {detail}")
            return
        self._later(self._started, sid, True,
                    f"▶️ started at {datetime.now():%H:%M} on {origin.host} in {origin.cwd}, "
                    f"tmux session {name}. Claude Code may attach it as a new session "
                    "(a new row) and leave this one stopped.")
        self._later(self.action_refresh)

    def _started(self, sid: str, ok: bool, note: str) -> None:
        """Say how the start went, and keep it on the session's stopped panel."""
        self.starting.discard(sid)
        self.diagnoses.pop(sid, None)  # ask its host again
        for acct in self.accounts:  # an account uuid the script names → its label
            if acct.uuid:
                note = note.replace(acct.uuid, f"{acct.label} ({acct.uuid[:8]})")
        self.start_notes[sid] = note
        self.notify(note[:300], severity="information" if ok else "error")
        self._show_mode(self._row(self.current))

    def action_open_web(self) -> None:
        if self.current and self._only_attached():
            webbrowser.open(web_url(self.current))

    def action_focus_input(self) -> None:
        """The message box; for a stopped session, the button that starts it."""
        if self.stopped_view is not None and self.stopped_view == self.current:
            self.query_one("#start", Button).focus()
        else:
            self.query_one("#msg", MessageBox).focus()

    def action_focus_list(self) -> None:
        self.query_one("#sessions", DataTable).focus()

    def action_toggle_focus(self) -> None:
        """Tab / Shift+Tab: jump between the session list and the message input,
        skipping the transcript. Dialogs keep the normal focus chain."""
        if self.screen is not self.screen_stack[0]:
            self.screen.focus_next()
        elif isinstance(self.focused, (MessageBox, Button)):
            self.action_focus_list()
        else:
            self.action_focus_input()
