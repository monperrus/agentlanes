"""Textual app: session list on top, transcript of the highlighted session below,
an input line to talk to it. Network calls run in worker threads."""

from __future__ import annotations

import webbrowser
from typing import Any, ClassVar

import httpx
from ccremote import ApiError, CredentialsSource, _api, web_url
from rich.console import RenderableType
from rich.markdown import Markdown
from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import DataTable, Footer, Input, Label, RichLog, Static, TextArea

from ._model import Entry, SessionRow, age, render_event, select_sessions, seq

POLL_EVENTS = 50  # newest events fetched per poll of the open session
ATTACHED = ("result", "error")  # stick to the tool call above; every other entry gets a blank line


def render_entry(e: Entry) -> RenderableType:
    if e.kind == "assistant":
        return Markdown(e.text)
    styles = {
        "you": ("📱 you ", "bold cyan"), "peer": (f"🔀 {e.who} ", "bold magenta"),
        "prompt": ("⌨️  ", "bold"), "tool": (f"🔧 {e.who} ", "dim"),
        "result": ("   ↳ ", "dim"), "error": ("   ↳ ❌ ", "red"),
        "task": ("⏳ ", "dim italic"),
        "permission": (f"✋ permission asked: {e.who} ", "bold yellow"),
        "turn": ("── end of turn ", "dim"),
    }
    prefix, style = styles.get(e.kind, ("", ""))
    body = "" if e.kind == "turn" else e.text
    return Text(prefix, style=style) + Text(body, style="" if e.kind in ("you", "peer") else style)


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
    #sessions { height: 40%; }
    #info { height: auto; padding: 0 1; background: $boost; }
    #log { height: 1fr; padding: 0 1; }
    #msg { dock: bottom; height: auto; max-height: 50%; }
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
        Binding("m", "focus_input", "Message"),
        Binding("escape", "focus_list", "List", show=False),
        Binding("tab", "toggle_focus", "List/message", show=False, priority=True),
        Binding("shift+tab", "toggle_focus", "List/message", show=False, priority=True),
    ]

    def __init__(self, http: httpx.Client, creds: CredentialsSource, interval: float = 5.0,
                 history: int = 100) -> None:
        super().__init__()
        self.http, self.creds = http, creds
        self.interval, self.history = interval, history
        self.show_archived = False
        self.rows: list[SessionRow] = []
        self.current: str | None = None  # session whose transcript is shown
        self.last_seq = 0

    def compose(self) -> ComposeResult:
        yield DataTable(id="sessions", cursor_type="row", zebra_stripes=True)
        yield Static(id="info")
        yield RichLog(id="log", wrap=True, markup=False, auto_scroll=True)
        yield MessageBox(placeholder="message to the highlighted session "
                                     "(Enter sends, Ctrl+J new line)",
                         soft_wrap=True, show_line_numbers=False, highlight_cursor_line=False,
                         id="msg")
        yield Footer()

    def on_mount(self) -> None:
        t = self.query_one("#sessions", DataTable)
        t.add_columns("", "", "title", "ctx", "age", "needs / status")
        self.action_refresh()
        self.set_interval(self.interval, self.poll)

    # --- data ----------------------------------------------------------------

    def _fail(self, err: Exception) -> None:
        msg = f"{err.status} {err.reason or ''}" if isinstance(err, ApiError) else str(err)
        self.notify(f"❌ {msg}"[:300], severity="error")

    @work(thread=True, exclusive=True, group="list")
    def action_refresh(self) -> None:
        try:
            raw = _api.list_sessions(self.http, self.creds())
        except (ApiError, httpx.HTTPError) as err:
            self.call_from_thread(self._fail, err)
            return
        self.call_from_thread(self._show_rows, select_sessions(raw, self.show_archived))

    def _show_rows(self, rows: list[SessionRow]) -> None:
        t = self.query_one("#sessions", DataTable)
        keep = self.current
        same_order = [r.id for r in rows] == [r.id for r in self.rows] and t.row_count
        self.rows = rows
        if same_order:  # the usual poll: rewrite cells in place, no clear, no cursor jump
            for r in rows:
                for col, value in zip(t.columns, self._cells(r), strict=True):
                    t.update_cell(r.id, col, value)
        else:
            t.clear()
            for r in rows:
                t.add_row(*self._cells(r), key=r.id)
        self.sub_title = f"{len(rows)} {'archived' if self.show_archived else 'live'} sessions"
        ids = [r.id for r in rows]
        if keep in ids:
            t.move_cursor(row=ids.index(keep))
        self._show_info()

    @staticmethod
    def _cells(r: SessionRow) -> tuple[str, ...]:
        return (r.dot, r.state, r.title[:40],
                "" if r.context_pct is None else f"{r.context_pct}%",
                age(r.last_event_at), r.summary[:120])

    def _row(self, sid: str | None) -> SessionRow | None:
        return next((r for r in self.rows if r.id == sid), None)

    def _show_info(self) -> None:
        r = self._row(self.current)
        info = self.query_one("#info", Static)
        if r is None:
            info.update("")
            return
        status = r.worker_status or "?"
        info.update(Text.assemble((f"{r.dot} {r.title}", "bold"), f"  {r.id}  {status}  ",
                                  (r.summary, "italic")))

    @on(DataTable.RowHighlighted, "#sessions")
    def highlighted(self, ev: DataTable.RowHighlighted) -> None:
        if ev.cursor_row != ev.data_table.cursor_row:
            return  # stale: the cursor moved again (e.g. list rebuilt) before we got here
        sid = ev.row_key.value
        if sid and sid != self.current:
            self.current, self.last_seq = sid, 0
            self.query_one("#log", RichLog).clear()
            self._show_info()
            self.load_events(sid, self.history)

    @work(thread=True, exclusive=True, group="events")
    def load_events(self, sid: str, limit: int) -> None:
        try:
            evs = _api.list_events(self.http, self.creds(), sid, limit=limit, order="desc")
        except (ApiError, httpx.HTTPError) as err:
            self.call_from_thread(self._fail, err)
            return
        self.call_from_thread(self._append, sid, evs)

    def _append(self, sid: str, events: list[dict[str, Any]]) -> None:
        if sid != self.current:  # the user moved on while we fetched
            return
        log = self.query_one("#log", RichLog)
        for ev in sorted(events, key=seq):
            if seq(ev) <= self.last_seq:
                continue
            self.last_seq = seq(ev)
            for entry in render_event(ev):
                if entry.kind not in ATTACHED and log.lines:
                    log.write(Text(""))
                log.write(render_entry(entry))

    def poll(self) -> None:
        self.action_refresh()
        if self.current:
            self.load_events(self.current, POLL_EVENTS)

    # --- actions ------------------------------------------------------------------

    @on(MessageBox.Submitted, "#msg")
    def submit(self, ev: MessageBox.Submitted) -> None:
        text = ev.value.strip()
        if not text or not self.current:
            return
        ev.box.clear()
        self.send(self.current, text)

    @work(thread=True, group="send")
    def send(self, sid: str, text: str) -> None:
        try:
            _api.send_user_message(self.http, self.creds(), sid, text)
        except (ApiError, httpx.HTTPError) as err:
            self.call_from_thread(self._fail, err)
            return
        self.call_from_thread(self.load_events, sid, POLL_EVENTS)

    @work(thread=True, group="send")
    def action_interrupt(self) -> None:
        sid = self.current
        if not sid:
            return
        try:
            _api.send_control_request(self.http, self.creds(), sid, {"subtype": "interrupt"})
        except (ApiError, httpx.HTTPError) as err:
            self.call_from_thread(self._fail, err)
            return
        self.call_from_thread(self.notify, "⏹ interrupt sent")

    def action_toggle_archived(self) -> None:
        self.show_archived = not self.show_archived
        self.current = None
        self.query_one("#log", RichLog).clear()
        self.action_refresh()

    def action_archive(self) -> None:
        r = self._row(self.current)
        if r is None:
            return
        verb = "restore" if r.archived else "archive"

        def answered(ans: str | None) -> None:
            if ans and ans.strip().lower() in ("y", "yes"):
                self._archive(r.id, r.archived)

        self.push_screen(Prompt(f"{verb} “{r.title}”? y/n"), answered)

    @work(thread=True, group="send")
    def _archive(self, sid: str, restore: bool) -> None:
        try:
            if restore:
                _api.unarchive_session(self.http, self.creds(), sid)
            else:
                _api.archive_session(self.http, self.creds(), sid)
        except (ApiError, httpx.HTTPError) as err:
            self.call_from_thread(self._fail, err)
            return
        self.call_from_thread(self.notify, "📦 archived" if not restore else "♻️ restored")
        self.call_from_thread(self.action_refresh)

    def action_rename(self) -> None:
        r = self._row(self.current)
        if r is None:
            return

        def answered(title: str | None) -> None:
            if title and title.strip() and title != r.title:
                self._rename(r.id, title.strip())

        self.push_screen(Prompt("new title", r.title), answered)

    @work(thread=True, group="send")
    def _rename(self, sid: str, title: str) -> None:
        try:
            _api.update_session(self.http, self.creds(), sid, {"title": title})
        except (ApiError, httpx.HTTPError) as err:
            self.call_from_thread(self._fail, err)
            return
        self.call_from_thread(self.action_refresh)

    def action_open_web(self) -> None:
        if self.current:
            webbrowser.open(web_url(self.current))

    def action_focus_input(self) -> None:
        self.query_one("#msg", MessageBox).focus()

    def action_focus_list(self) -> None:
        self.query_one("#sessions", DataTable).focus()

    def action_toggle_focus(self) -> None:
        """Tab / Shift+Tab: jump between the session list and the message input,
        skipping the transcript. Dialogs keep the normal focus chain."""
        if self.screen is not self.screen_stack[0]:
            self.screen.focus_next()
        elif isinstance(self.focused, MessageBox):
            self.action_focus_list()
        else:
            self.action_focus_input()
