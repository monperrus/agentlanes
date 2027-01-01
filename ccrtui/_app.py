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
from rich.text import Text
from textual import on, work
from textual.actions import SkipAction
from textual.app import App, ComposeResult, ScreenStackError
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
    FAILURES,
    Account,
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
    Reading,
    Refused,
    SessionRow,
    View,
    allow,
    answer_for,
    connect,
    deny,
    explain,
    type_into,
)

from . import _quota, _unwrap
from ._format import age, cache_icon, footer
from ._links import LinkedMarkdown

DIALOG_LINES = 25  # last lines of a closed slash-command dialog shown
SENT_POLLS = (0.0, 1.0, 2.0, 4.0, 8.0)  # seconds after a send to read the transcript again
DIAGNOSE_EVERY = 300  # seconds before a disconnected session's host is asked about it again
START_GRACE = 180  # seconds a session just started has to connect before it may be archived
PANES_EVERY = 300  # seconds between fleet censuses (one takes ~30 s) mapping sessions to panes
ACTIVITY_EVERY = 15  # seconds between looks at when the sessions only their hosts know were active
QUOTA_EVERY = 300  # seconds between reads of the accounts' quotas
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
        return LinkedMarkdown(e.text)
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
    #lacks { width: auto; max-width: 100%; height: auto; padding: 0 1; color: $text-muted; }
    #quota { width: auto; max-width: 100%; height: auto; padding: 0 1; background: $boost; }
    #right { width: 1fr; height: 1fr; }
    #info { height: auto; padding: 0 1; background: $boost; }
    #pending { height: auto; padding: 0 1; background: $warning 30%; display: none; }
    #log { height: 1fr; padding: 0 1; }
    #outbox { height: auto; max-height: 30%; padding: 0 1; color: $text-muted; display: none; }
    #msg { height: auto; max-height: 50%; }
    #meter { height: auto; padding: 0 1; color: $text-muted; }
    /* While you type in the message box, popups show over the list, not over the box */
    .typing ToastRack { align: left bottom; }
    .typing ToastHolder { align-horizontal: left; }
    .typing Toast { max-width: 100%; }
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
        Binding("c", "attach", "To Remote Control"),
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
        self.agents = connect(http, creds, fleet=restarter, panes=panes, typer=typer,
                              platform=platform, accounts=accounts, history=history,
                              others=lanes or [])
        # Why the list may lack sessions, said below it; "" once a census is done
        self.lacks = ("⏳ waiting for the fleet census" if panes is not None else
                      "💡 no fleet census: Remote Control and ACP only")
        self.attaching: set[str] = set()  # sessions being put on Remote Control
        self.starting: set[str] = set()  # sessions whose start is under way
        self.started: dict[str, datetime] = {}  # session → when it was last started
        # What the hosts of the disconnected sessions said: they are not listed, and
        # archived once their host says that no process runs them
        self.diagnoses: dict[str, Diagnosis] = {}
        self.diagnosing: set[str] = set()
        self.desktop_clipboard: Callable[[str], bool] = desktop_clipboard
        self.reading: set[str] = set()  # sessions being read
        self.read_errors: dict[str, str] = {}  # session → why its last read failed, once said
        self.interval = interval
        self.show_archived = False
        self.rows: list[SessionRow] = []
        self.current: str | None = None  # session whose transcript is shown
        self.drafts: dict[str, str] = {}  # session → unsent text typed for it
        self.outbox: dict[str, list[str]] = {}  # session → sent texts its transcript lacks yet
        self.shown: Reading | None = None  # what is drawn of `current`
        self.answered: set[str] = set()  # prompts you answered, by request id

    def compose(self) -> ComposeResult:
        with Horizontal():
            with Vertical(id="left"):
                yield DataTable(id="sessions", cursor_type="row", zebra_stripes=True,
                                header_height=2)
                yield Static(self.lacks, id="lacks", markup=False)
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
            self._show_rows()
        self.action_refresh()
        self.refresh_quotas()
        self.set_interval(QUOTA_EVERY, self.refresh_quotas)
        self.set_interval(60, self._show_quotas)  # the time left until each reset
        self.refresh_accounts()
        self.set_interval(self.interval, self.poll)
        if self.agents.find_panes is not None:
            self.refresh_panes()
            self.set_interval(PANES_EVERY, self.refresh_panes)
        self.refresh_activity()
        self.set_interval(ACTIVITY_EVERY, self.refresh_activity)
        self.watch(self.screen, "focused", self._hold_layout, init=False)

    # --- typing --------------------------------------------------------------

    @property
    def _typing(self) -> str | None:
        """The session whose message box has the focus, or gets it back with the terminal
        window's: Textual takes the focus away while another window has it."""
        focused = self.focused or self._last_focused_on_app_blur
        return self.current if isinstance(focused, MessageBox) else None

    def _hold_layout(self) -> None:
        """While you type, the message box keeps its place and its width, whatever the list and
        the line under the box come to say, and popups stay over the list."""
        if not self.screen_stack:  # the app has closed
            return
        base = self.screen_stack[0]
        typing = self._typing is not None
        if typing == base.has_class("typing"):
            return
        try:
            left, meter = self.query_one("#left"), self.query_one("#meter")
        except NoMatches:  # the app is closing, its widgets are being removed
            return
        width = left.region.width if typing else None
        left.styles.width = width
        meter.styles.height = meter.region.height if typing else None
        for rack in base.query("ToastRack"):
            rack.styles.width = width
        base.set_class(typing, "typing")

    # --- data ----------------------------------------------------------------

    def _later(self, fn: Callable[..., object], *args: object) -> None:
        """Run *fn* on the UI thread from a worker thread. A fetch that lands while the
        app shuts down has no screen left to draw on: drop it."""
        def guarded() -> None:
            try:
                fn(*args)
            except (NoMatches, ScreenStackError):  # its widgets are gone, or its screen too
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

    def _warn(self, why: str) -> None:
        self.notify(why, severity="warning")

    @work(thread=True, exclusive=True, group="accounts")
    def refresh_accounts(self) -> None:
        try:
            changed = self.agents.discover()
        except (OSError, ValueError, subprocess.SubprocessError) as err:
            self._later(self._fail, err)
            return
        if changed:
            self._later(self.action_refresh)
            self._later(self.refresh_quotas)

    @work(thread=True, exclusive=True, group="quota")
    def refresh_quotas(self) -> None:
        """Read every account's quota. A failure shows in the account's line, no popup."""
        self.agents.refresh_quotas()
        self._later(self._show_quotas)

    def _show_quotas(self) -> None:
        self.query_one("#quota", Static).update(_quota.render(self.agents.quotas()))

    @work(thread=True, exclusive=True, group="list")
    def action_refresh(self) -> None:
        """List the sessions again."""
        for why in self.agents.refresh():
            self._later(self._fail, RuntimeError(why))
        self._later(self._show_rows)
        self._later(self._sweep)

    def _show_rows(self) -> None:
        typing = self._typing
        rows = self.agents.rows(self.show_archived, keep=typing)
        if typing not in [r.id for r in rows] and (kept := self._row(typing)) is not None:
            # No lane lists it any more. Were its row to go, the cursor, and with it what you
            # type, would go to another session.
            rows.insert(self.rows.index(kept), kept)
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
        return (self._mark(r) + ("\n🔒" if r.sandboxed else ""),
                Text.assemble(r.title[:40].replace("\n", " "), "\n", (what[:40], "dim")),
                Text.assemble(age(r.last_event_at), cache_icon(r.cache), "\n", (age(r.created_at), "dim")))

    def _mark(self, r: SessionRow) -> str:
        return "📦" if r.archived else "⚪" if r.stopped else r.state

    def _typing_to(self, sid: str) -> bool:
        """The message box has the focus, for *sid*: were its row to go, the keys being
        typed would reach another session, or act on the list."""
        return sid == self._typing

    def _sweep(self) -> None:
        """Archive the disconnected sessions that no process runs. Their hosts are asked first: a
        lost network disconnects live sessions too."""
        stopped = self.agents.stopped()
        ids = {r.id for r in stopped}
        self.diagnoses = {k: v for k, v in self.diagnoses.items() if k in ids}
        now = datetime.now()
        for r in stopped:
            if r.id in self.diagnosing or r.id in self.starting or self._typing_to(r.id):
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
        whose = f"{owner}  " if (owner := self.agents.owner(r.id)) else ""
        info.update(Text.assemble((f"{self._mark(r)} {r.title}", "bold"), f"  {r.id}  {status}  ",
                                  (whose, "dim"), (r.summary, "italic")))

    def _show_meter(self, r: SessionRow | None) -> None:
        self.query_one("#meter", Static).update(
            Text(footer(r, self.agents.lane_name(r.id)) if r is not None else ""))

    @work(thread=True, group="diagnose")
    def _archive_if_gone(self, r: SessionRow) -> None:
        diag, archived = self.agents.diagnose(r.id), False
        try:  # still disconnected? the answer may have taken a minute
            archived = diag.gone and self.agents.archive_stopped(r.id)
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
        """Show *sid* from scratch: what is known of it, then what it shows now."""
        self.shown = None
        self._show_pending()
        log = self.query_one("#log", Transcript)
        log.clear()
        log.following = True
        if (known := self.agents.peek(sid)) is not None:
            self._draw(sid, known)
        self._read(sid)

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
                self.call_after_refresh(self._hold_layout)  # the box may have had the focus first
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

    def _read(self, sid: str) -> None:
        """Read what *sid*, the current session, shows now, unless that is under way."""
        if sid not in self.reading:
            self.reading.add(sid)
            self._fetch(sid, self.shown)

    @work(thread=True, group="read")
    def _fetch(self, sid: str, shown: Reading | None) -> None:
        try:
            reading = self.agents.read(sid, shown)
        except FAILURES as err:
            self._later(self._unread, sid, err)
            return
        finally:
            self.reading.discard(sid)
        self.read_errors.pop(sid, None)
        self._later(self._draw, sid, reading)

    def _unread(self, sid: str, err: Exception) -> None:
        why = explain(err)
        if sid == self.current and self.read_errors.get(sid) != why:  # said once
            self._fail(err)
        self.read_errors[sid] = why

    def _draw(self, sid: str, reading: Reading) -> None:
        """Show *reading* of *sid*: only what is new of a transcript that goes on, all of it when
        it is another one, or a screen."""
        old = self.shown
        if sid != self.current or reading is old:  # the user moved on, or nothing new
            return
        if old is not None and (reading.cursor < old.cursor  # overtaken by a later read
                                or (old.entries and not reading.entries)):  # its file is gone
            return
        self.shown = reading
        log = self.query_one("#log", Transcript)
        if reading.view is not None:
            if old is None or old.view is None or old.view.screen != reading.view.screen:
                # without the right border of a box or split: it would only make lines wrap
                self._redraw(log, [Text(re.sub(r"\s+│\s*$", "", line))
                                   for line in reading.view.screen.splitlines()])
            self._show_pending()
            return
        known = old.entries if old is not None else ()
        if goes_on := reading.entries[:len(known)] == known:
            new = reading.entries[len(known):]
        else:
            new = reading.entries
        lines: list[RenderableType] = []
        for entry in new:
            if entry.kind in ("prompt", "you"):
                self._arrived(sid, entry.text)
            if entry.kind not in ATTACHED and (lines or (goes_on and log.lines)):
                lines.append(Text(""))
            lines.append(render_entry(entry))
        if goes_on:
            follow = log.following
            for line in lines:
                log.write(line, scroll_end=follow)
        else:
            self._redraw(log, lines)
        self._show_pending()

    def _redraw(self, log: Transcript, lines: list[Any]) -> None:
        """Replace all of the transcript; a reader who scrolled up stays where they are."""
        follow, y = log.following, log.scroll_y
        log.clear()
        for line in lines:
            log.write(line, scroll_end=follow)
        if not follow:
            log.scroll_to(y=y, animate=False)
            log.following = False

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

    @work(thread=True, group="send")
    def _press(self, sid: str, key: str) -> None:
        """Press *key* in the pane of *sid*, if it still shows the dialog you see here."""
        try:
            reading = self.agents.press(sid, key)
        except Refused as err:
            self._later(self._warn, str(err))
            return
        except FAILURES as err:
            self._later(self._fail, err)
            return
        if reading.view is not None and reading.view.alive and not reading.view.pressed:
            self._later(self.notify, "❌ nothing pressed: its pane shows something else now")
        self._later(self._draw, sid, reading)
        self._later(self._show_rows)

    def _dialog(self) -> View | None:
        """The pane of the current session, when that is all there is of it and it asks something."""
        view = self.shown.view if self.shown is not None else None
        return view if view is not None and view.dialog else None

    @work(thread=True, exclusive=True, group="activity")
    def refresh_activity(self) -> None:
        """Order the list again when a session was active, or asks you something, that only its
        host can say."""
        if self.agents.refresh_activity():
            self._later(self._show_rows)

    def _refused(self, operation: str) -> bool:
        """Whether the current session's lane does not do *operation*; says why."""
        if why := self.agents.refusal(self.current, operation):
            self._warn(why)
        return bool(why)

    @property
    def pending(self) -> dict[str, Permission]:
        """The open prompts of the current session that you have not answered here."""
        found = self.shown.pending if self.shown is not None else {}
        return {k: v for k, v in found.items() if k not in self.answered}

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
        if self.current:
            self._read(self.current)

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
        try:
            self.agents.census()
        except FAILURES as err:
            self._later(self._fail, err)
            self._later(self._show_lacks, "⚠️ the last fleet census failed")
        else:
            self._later(self._show_lacks, "")
            self._later(self._show_rows)
            self._later(self.action_refresh)
            self._later(self.refresh_activity)
        self._later(self.refresh_accounts)

    def _show_lacks(self, why: str) -> None:
        self.lacks = why
        line = self.query_one("#lacks", Static)
        line.update(why)
        line.display = bool(why)

    @work(thread=True, group="send")
    def send(self, sid: str, text: str) -> None:
        """Send *text*; what was not sent goes back to the draft."""
        try:
            sent = self.agents.send(sid, text)
        except NotSent as err:
            if err.reading is not None:
                self._later(self._draw, sid, err.reading)
            self._later(self._unsent, sid, text, str(err),
                        "❔ not known if sent" if err.maybe else "❌ not sent")
            return
        if not sent.echoed:
            self._later(self._drop_sent, sid, text)
        if sent.left:
            self._later(self._left, sid, sent.note)
            return
        if sent.note:
            self._later(self.notify, sent.note)
        if sent.dialog.strip():
            self._later(self._show_dialog, text, sent.dialog)
        self._later(self._poll_soon, sid)

    def _left(self, sid: str, note: str) -> None:
        """You left *sid*: its row goes. Back to the list first, or what you type next would reach
        the session that takes its place. If you type already, it goes once you leave the box."""
        if self._typing_to(sid) and not self.query_one("#msg", MessageBox).text:
            # not focus(), which acts later: _show_rows keeps the row of a focused box
            self.screen.set_focus(self.query_one("#sessions", DataTable))
        title = r.title if (r := self._row(sid)) is not None else sid
        self._show_rows()
        self.notify(f"👋 left {title}: {note}")

    def _show_dialog(self, command: str, screen: str) -> None:
        """What the dialog *command* opened in the pane showed, before it was closed."""
        lines = [ln.rstrip() for ln in screen.splitlines() if ln.strip()]
        self.notify("\n".join(lines[-DIALOG_LINES:]), title=f"{command.split()[0]} (closed)",
                    timeout=30)

    def _poll_soon(self, sid: str) -> None:
        """Read *sid*'s transcript a few times soon after a send, not only at the next
        poll: the prompt reaches the API a second or a few after it was typed."""
        def again() -> None:
            if self.current == sid:
                self._read(sid)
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
        try:
            self.agents.interrupt(sid)
        except Refused as err:
            self._later(self._warn, str(err))
        except FAILURES as err:
            self._later(self._fail, err)
        else:
            self._later(self.notify, "⏹ interrupt sent")
            self._later(self._poll_soon, sid)

    def action_allow(self) -> None:
        if self._refused("answer"):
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
        if self._refused("answer"):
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
        self.answered.add(perm.request_id)
        self._show_pending()
        self._send_answer(sid, perm, response)

    @work(thread=True, group="send")
    def _send_answer(self, sid: str, perm: Permission, response: dict[str, Any]) -> None:
        try:
            self.agents.answer(sid, perm, response)
        except FAILURES as err:
            self._later(self._fail, err)
            return
        self._later(self._poll_soon, sid)

    def action_toggle_archived(self) -> None:
        self.show_archived = not self.show_archived
        self._switch(None)
        self.shown = None
        self._show_pending()
        self.query_one("#log", RichLog).clear()
        self.action_refresh()

    def action_archive(self) -> None:
        """No confirmation: `s` in the archived view undoes it."""
        r = self._row(self.current)
        if r is None or self._refused("archive"):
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
        except FAILURES as err:
            self._later(self._fail, err)
            return
        self._later(self.notify, done)
        self._later(self.action_refresh)

    def _not_archived(self, title: str, why: str) -> None:
        self.notify(f"❌ {title} not archived, its process may still run: {why}"[:300],
                    severity="error")

    def action_rename(self) -> None:
        r = self._row(self.current)
        if r is None or self._refused("rename"):
            return

        def answered(title: str | None) -> None:
            if title and title.strip() and title != r.title:
                self._rename(r.id, title.strip())

        self.push_screen(Prompt("new title", r.title), answered)

    @work(thread=True, group="send")
    def _rename(self, sid: str, title: str) -> None:
        try:
            self.agents.rename(sid, title)
        except FAILURES as err:
            self._later(self._fail, err)
            return
        self._later(self.action_refresh)

    def action_start(self) -> None:
        """Start the highlighted archived session again: restored, then resumed."""
        r = self._row(self.current)
        if r is None or self._refused("start") or not r.archived or r.id in self.starting:
            return
        self.starting.add(r.id)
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
        self.starting.discard(sid)
        self.diagnoses.pop(sid, None)  # ask its host again
        if ok:
            self.started[sid] = datetime.now()
        self.notify(note[:400], severity="information" if ok else "error")
        self.action_refresh()

    def action_attach(self) -> None:
        """Put the highlighted session, which has only its tmux pane, on Remote Control."""
        if (sid := self.current) and not self._refused("attach") and sid not in self.attaching:
            self.attaching.add(sid)
            self.notify("⏳ typing /rc into its pane")
            self._to_remote_control(sid)

    @work(thread=True, group="send")
    def _to_remote_control(self, sid: str) -> None:
        try:
            new = self.agents.attach(sid)
        except (NotSent, Refused) as err:
            self._later(self._warn, str(err))
        except FAILURES as err:
            self._later(self._fail, err)
        else:
            self._later(self._attached, sid, new)
        finally:
            self.attaching.discard(sid)

    def _attached(self, sid: str, new: str) -> None:
        """Its row is the one on Remote Control now: go there with it, and with what you typed."""
        here = self.current == sid
        draft = self.drafts.pop(sid, "")
        self.drafts.setdefault(new, self.query_one("#msg", MessageBox).text if here else draft)
        self._show_rows()
        ids = [r.id for r in self.rows]
        if here and new in ids:
            self.query_one("#sessions", DataTable).move_cursor(row=ids.index(new))
        self.notify("✅ on Remote Control")
        self.refresh_panes()  # a message to it needs to know its pane

    def action_open_web(self) -> None:
        if self.current and not self._refused("open"):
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
