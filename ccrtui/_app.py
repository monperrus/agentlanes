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
from typing import Any, ClassVar, Self, cast

import httpx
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

from agentlanes import (
    API_FAILURES,
    FAILURES,
    Account,
    Agents,
    CredentialsSource,
    Diagnosis,
    Entry,
    Fleet,
    Lane,
    NotSent,
    NotStarted,
    NotTerminated,
    Pane,
    Permission,
    SessionRow,
    View,
    allow,
    answer_for,
    deny,
    explain,
    render_event,
    seq,
    track_permission,
    type_into,
)

from . import _quota, _unwrap
from ._format import age, footer

DIALOG_LINES = 25  # last lines of a closed slash-command dialog shown
SENT_POLLS = (0.0, 1.0, 2.0, 4.0, 8.0)  # seconds after a send to read the transcript again
POLL_EVENTS = 50  # newest events fetched per poll of the open session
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
                 panes: Callable[[], dict[str, Pane]] | None = None,
                 typer: Callable[[Pane, str], object] = type_into,
                 restarter: Fleet | None = None,
                 accounts: Callable[[list[Account]], list[Account]] | None = None,
                 lanes: list[Lane] | None = None) -> None:
        super().__init__()
        # The sessions, how each is reached, and what is known of them. Here: what is shown,
        # and when to ask again.
        self.agents = Agents(http, creds, platform=platform, panes=panes, typer=typer,
                             fleet=restarter, accounts=accounts, lanes=lanes)
        self.started: dict[str, datetime] = {}  # session → when it was last started
        # What the hosts of the disconnected sessions said: they are not listed, and
        # archived once their host says that no process runs them
        self.diagnoses: dict[str, Diagnosis] = {}
        self.diagnosing: set[str] = set()
        self.desktop_clipboard: Callable[[str], bool] = desktop_clipboard
        # Looks at the panes of the sessions not on Remote Control
        self.looked: dict[str, datetime] = {}
        self.looking: set[str] = set()
        self.look_errors: dict[str, str] = {}
        self.interval, self.history = interval, history
        self.show_archived = False
        self.rows: list[SessionRow] = []
        self.current: str | None = None  # session whose transcript is shown
        self.drafts: dict[str, str] = {}  # session → unsent text typed for it
        self.outbox: dict[str, list[str]] = {}  # session → sent texts its transcript lacks yet
        self.last_seq = 0
        self.pending: dict[str, Permission] = {}  # open can_use_tool requests of `current`
        self.tools: dict[str, str] = {}  # tool_use id → tool name, in `current`'s transcript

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
        if self.agents.remember():  # until the census is done
            self._show_rows([])
        self.action_refresh()
        self.refresh_quotas()
        self.set_interval(QUOTA_EVERY, self.refresh_quotas)
        self.set_interval(60, self._show_quotas)  # the time left until each reset
        if self.agents.find_accounts is not None:
            self.refresh_accounts()
        self.set_interval(self.interval, self.poll)
        if self.agents.find_panes is not None:
            self.refresh_panes()
            self.set_interval(PANES_EVERY, self.refresh_panes)
        if self.agents.lanes:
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
        self.notify(f"❌ {explain(err)}"[:300], severity="error")

    @work(thread=True, exclusive=True, group="accounts")
    def refresh_accounts(self) -> None:
        try:
            changed = self.agents.refresh_accounts()
        except (OSError, ValueError, subprocess.SubprocessError) as err:
            self._later(self._fail, err)
            return
        if changed:
            self._later(self.action_refresh)
            self._later(self.refresh_quotas)

    @work(thread=True, exclusive=True, group="quota")
    def refresh_quotas(self) -> None:
        """Read every account's quota. A failure shows in the account's line, no popup."""
        for acct in list(self.agents.accounts):
            self.agents.read_quota(acct)
            self._later(self._show_quotas)

    def _show_quotas(self) -> None:
        accounts, quotas = self.agents.accounts, self.agents.quotas
        self.query_one("#quota", Static).update(_quota.render(
            [(a.label if len(accounts) > 1 else "", quotas[a.uuid]) for a in accounts
             if a.uuid in quotas]))

    @work(thread=True, exclusive=True, group="list")
    def action_refresh(self) -> None:
        """List every account's sessions again."""
        found = self.agents.refresh()
        for why in found.errors:
            self._later(self._fail, RuntimeError(why))
        if found.ok:
            self._later(self._show_rows, found.archived if self.show_archived else found.live)
            self._later(self._sweep, [r for r in found.live if r.stopped])

    def _show_rows(self, rows: list[SessionRow]) -> None:
        rows = [r for r in rows if not r.stopped or self._typing_to(r.id)]
        if not self.show_archived:
            rows = self.agents.rows(rows)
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
            if (self.agents.fleet is None or r.id in self.diagnosing or r.id in self.agents.starting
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
        acct = self.agents.account_of.get(r.id)
        whose = f"{acct.label} on {acct.where}  " if acct and len(self.agents.accounts) > 1 else ""
        info.update(Text.assemble((f"{self._mark(r)} {r.title}", "bold"), f"  {r.id}  {status}  ",
                                  (whose, "dim"), (r.summary, "italic")))

    def _show_meter(self, r: SessionRow | None) -> None:
        self.query_one("#meter", Static).update(Text(footer(r) if r is not None else ""))

    @work(thread=True, group="diagnose")
    def _archive_if_gone(self, r: SessionRow) -> None:
        diag, archived = self.agents.diagnose(r.id), False
        try:  # still disconnected? the answer may have taken a minute
            archived = diag.gone and self.agents.archive_disconnected(r.id)
        except FAILURES as err:
            self._later(self._fail, err)
        self._later(self._swept, r, diag, archived)

    def _swept(self, r: SessionRow, diag: Diagnosis, archived: bool) -> None:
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
        if sid in self.agents.unattached:
            if (v := self.agents.views.get(sid)) is not None:
                self._show_view(sid, v)
            self._look(sid)
            return
        if self.agents.lane_of(sid) is not None:
            self._read_lane(sid)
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
        try:
            events = self.agents.events(sid, limit, fill)
        except API_FAILURES as err:
            self._later(self._fail, err)
            return
        self._later(self._append, sid, events)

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
            view = self.agents.look(sid)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as err:
            why, u = explain(err), self.agents.unattached.get(sid)
            if sid == self.current and self.look_errors.get(sid) != why:  # said once
                self._later(self._fail, RuntimeError(f"{u.pane if u else sid}: {why}"))
            self.look_errors[sid] = why
            return
        finally:
            self.looked[sid] = datetime.now()
            self.looking.discard(sid)
        if view is not None:
            self.look_errors.pop(sid, None)
            self._later(self._show_view, sid, view)

    def _show_view(self, sid: str, view: View) -> None:
        """Keep what the pane of *sid* shows; draw it when *sid* is the current session."""
        old, self.agents.views[sid] = self.agents.views.get(sid), view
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
        try:
            view = self.agents.press(sid, key)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as err:
            self._later(self._fail, err)
            return
        if view is None:
            return
        if view.alive and not view.pressed:
            self._later(self.notify, "❌ nothing pressed: its pane shows something else now")
        self._later(self._show_view, sid, view)
        self._later(self.action_refresh)

    @work(thread=True, exclusive=True, group="activity")
    def refresh_activity(self) -> None:
        """Order the list again when a session of another harness was active, or asks you
        something."""
        if self.agents.refresh_activity():
            self._later(self.action_refresh)

    @work(thread=True, group="events")
    def _read_lane(self, sid: str) -> None:
        """Show *sid*'s transcript from the file its harness writes, whole each time: the
        file is tailed, not paged, so a redraw costs one read and never misses a line."""
        try:
            entries = self.agents.read(sid)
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
        if (lane := self.agents.lane_of(self.current)) is not None:
            self.notify(f"{lane.kind} session: this key is for Claude sessions only",
                        severity="warning")
            return False
        if self.current not in self.agents.unattached:
            return True
        self.notify("not on Remote Control: do this in its tmux pane "
                    f"({self.agents.unattached[self.current].pane})", severity="warning")
        return False

    def _first_pending(self) -> Permission | None:
        return next(iter(self.pending.values()), None)

    def _show_pending(self) -> None:
        w = self.query_one("#pending", Static)
        perm = self._first_pending()
        w.display = perm is not None
        if (view := self.agents.dialog(self.current)) is not None:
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
        for sid in self.agents.unattached:
            at = self.looked.get(sid)
            if sid == self.current or at is None \
                    or (datetime.now() - at).total_seconds() > LOOK_EVERY:
                self._look(sid)
        if self.current in self.agents.unattached:
            return
        if self.current and self.agents.lane_of(self.current) is not None:
            self._read_lane(self.current)
            return
        if self.current:
            self.load_events(self.current, POLL_EVENTS)

    # --- actions ------------------------------------------------------------------

    @on(MessageBox.Submitted, "#msg")
    def submit(self, ev: MessageBox.Submitted) -> None:
        text = ev.value.strip()
        if not text or not self.current:
            return
        if (view := self.agents.dialog(self.current)) is not None:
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
        if self.agents.find_accounts is not None:
            self._later(self.refresh_accounts)

    def _load_panes(self) -> None:
        try:
            self.agents.census()
        except (OSError, ValueError, subprocess.SubprocessError) as err:
            self._later(self._fail, err)
            return
        self._later(self._found_agents)

    def _found_agents(self) -> None:
        self.agents.adopt_census()
        if self.agents.fleet is None:
            return
        if self.agents.lanes:
            self.refresh_activity()
        if self.agents.unattached or self.agents.lanes:
            self.poll()

    @work(thread=True, group="send")
    def send(self, sid: str, text: str) -> None:
        """Send *text*; what was not sent goes back to the draft. A session the last census did
        not map triggers a new one before giving up."""
        if self.agents.unmapped(sid):
            self._load_panes()
        try:
            sent = self.agents.send(sid, text)
        except NotSent as err:
            if err.view is not None:
                self._later(self._show_view, sid, err.view)
            self._later(self._unsent, sid, text, str(err),
                        "❔ not known if sent" if err.maybe else "❌ not sent")
            return
        except API_FAILURES as err:
            self._later(self._fail, err)
            self._later(self._drop_sent, sid, text)
            return
        if sent.view is not None:
            self._later(self._show_view, sid, sent.view)
        if not sent.echoed:
            self._later(self._drop_sent, sid, text)
        if sid in self.agents.unattached:
            self._later(self._look, sid)
            return
        if sent.dialog.strip():
            self._later(self._show_dialog, text, sent.dialog)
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
            if self.current == sid and self.agents.lane_of(sid) is not None:
                self._read_lane(sid)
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
        if sid in self.agents.unattached:
            if self.agents.dialog(self.current) is None:  # on a dialog Escape means no: that is `n`
                self._later(self._press, sid, "Escape")
            return
        if (lane := self.agents.lane_of(sid)) is not None:
            self.notify(f"{lane.kind} session: no interrupt over this lane", severity="warning")
            return
        try:
            self.agents.interrupt(sid)
        except API_FAILURES as err:
            self._later(self._fail, err)
            return
        self._later(self.notify, "⏹ interrupt sent")

    def action_allow(self) -> None:
        if self.agents.lane_of(self.current) is not None:
            self._only_attached()  # says why
            return
        if (view := self.agents.dialog(self.current)) is not None and self.current is not None:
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
        if self.agents.lane_of(self.current) is not None:
            self._only_attached()  # says why
            return
        if self.agents.dialog(self.current) is not None and self.current is not None:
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
            self.agents.answer(sid, perm, response)
        except API_FAILURES as err:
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
        """Archive *r* once its process is gone, or restore it."""
        done = "♻️ restored (archived again if no process runs it: s starts it)"
        try:
            if r.archived:
                self.agents.restore(r.id)
            else:
                done = f"📦 archived: {self.agents.archive(r)}"
        except NotTerminated as err:
            self._later(self._not_archived, r.title, str(err))
            return
        except API_FAILURES as err:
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
            self.agents.rename(sid, title)
        except API_FAILURES as err:
            self._later(self._fail, err)
            return
        self._later(self.action_refresh)

    def action_start(self) -> None:
        """Start the highlighted archived session again: restored, then resumed."""
        r = self._row(self.current)
        if r is not None and self.agents.lane_of(r.id) is not None:
            self._only_attached()  # says why
            return
        if r is None or not r.archived or self.agents.fleet is None or r.id in self.agents.starting:
            return
        self.agents.starting.add(r.id)
        self.notify("⏳ looking for where it ran, then starting it there")
        self._start(r.id, r.title)

    @work(thread=True, group="start")
    def _start(self, sid: str, title: str) -> None:
        try:
            origin, name = self.agents.start(sid, title)
        except NotStarted as err:
            self._later(self._started, sid, False, f"❌ {err}")
            return
        self._later(self._started, sid, True,
                    f"▶️ started at {datetime.now():%H:%M} on {origin.host} in {origin.cwd}, "
                    f"tmux session {name}: listed once it connects (a: back to the live list)")

    def _started(self, sid: str, ok: bool, note: str) -> None:
        """Say how the start went. One that failed after the restore is archived again by
        the next sweep."""
        self.agents.starting.discard(sid)
        self.diagnoses.pop(sid, None)  # ask its host again
        if ok:
            self.started[sid] = datetime.now()
        self.notify(note[:400], severity="information" if ok else "error")
        self.action_refresh()

    def action_open_web(self) -> None:
        if self.current and self._only_attached():
            webbrowser.open(self.agents.url(self.current))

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
