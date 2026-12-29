"""The lane to the agents behind a Harness Remote daemon (https://github.com/giuliastro/harness-remote).

The daemon runs agents that speak the Agent Client Protocol (ACP) on their stdio, and serves their
sessions over HTTP: this lane speaks that HTTP API. The daemon lists every session its agents have on
disk, run by it or not. Listed here are those at work, and those used in the last `RECENT` that no
other lane serves: two processes that write one session would fork it.

Reading a session makes the daemon load it, which for Claude Code starts a process.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
import keyring
from keyring.errors import KeyringError

from ._base import Lane, NotSent, Reading, Refused, Sent
from ._lanes import CODEX_QUEUE_SCHEME, CONTROL_SCHEME, status_of
from ._model import Entry, Json, Permission, SessionRow, _call, _clip
from ._tmux import RC_SCHEME, Pane

URL = "https://harness.example.org"
USER = "harness"
# Asked even when they do not run yet, which starts them. The others are listed only while they
# run: a look would start each of them again, for up to 10 s.
AGENTS = ("agentknit", "claude")
RECENT = 24 * 3600  # seconds an idle session stays listed after its last use
PAGE = 50  # messages per read
LEAVE = ("/exit", "/quit")  # handled here: to an agent behind ACP they are a prompt like another
LEFT_GRACE = 60  # seconds after leaving a session in which its last turn may still be ending
ELSEWHERE = (RC_SCHEME, "tmux://", CODEX_QUEUE_SCHEME, CONTROL_SCHEME)  # what the other lanes use


@dataclass(frozen=True)
class Session:
    """One session of the daemon."""

    agent: str
    id: str  # the agent's own
    title: str
    cwd: str
    used: float  # epoch seconds
    created: float
    busy: bool

    @property
    def row_id(self) -> str:
        return f"acp-{self.agent}-{self.id}"

    @property
    def path(self) -> str:
        return f"/v1/agents/{quote(self.agent, safe='')}/session/{quote(self.id, safe='')}"


def saved_password(url: str) -> str:
    """The daemon's password in the keyring, where `remote-agent login` puts it. Raises
    LookupError."""
    service = f"harness-remote-{_host(url)}"
    try:
        password = keyring.get_password(service, USER)
    except KeyringError as err:
        raise LookupError(f"the keyring did not give {service}: {err!r}") from err
    if not password:
        raise LookupError(f"no password {service}/{USER} in the keyring: run `remote-agent login`")
    return password


def _host(url: str) -> str:
    return (urlsplit(url).hostname or url).split(".")[0]


def _busy(status: Any) -> bool:
    # written as "idle" or as {"type": "idle"}, depending on the session
    return (status.get("type") if isinstance(status, dict) else status) == "busy"


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat() if seconds else ""


def message_entries(message: Json) -> list[Entry]:
    """The transcript entries of one message: its text, reasoning and tool calls, in order."""
    info, out = message.get("info") or {}, []
    for part in message.get("parts") or []:
        kind, text = part.get("type"), str(part.get("text") or "")
        if kind == "text" and text.strip():
            out.append(Entry("you" if info.get("role") == "user" else "assistant", text))
        elif kind == "reasoning" and text.strip():
            out.append(Entry("thinking", text.strip()))
        elif kind == "tool":
            state, name = part.get("state") or {}, str(part.get("tool") or "")
            given = state.get("input")
            what = (_call(name, given) if isinstance(given, dict) and given
                    else _clip(str(state.get("title") or "")))
            out.append(Entry("tool", what, who=name))
            if state.get("status") == "error":
                out.append(Entry("error", _clip(str(state.get("error") or state.get("output")
                                                    or "failed"), 3)))
            elif state.get("status") == "completed":
                out.append(Entry("result", _clip(str(state.get("output") or ""), 3)))
    if error := info.get("error"):
        out.append(Entry("error", str(error.get("message") or error)
                         if isinstance(error, dict) else str(error)))
    return out


def transcript(messages: list[Json], busy: bool) -> tuple[Entry, ...]:
    """The entries of *messages*, with the end of each turn, which the daemon does not mark."""
    out: list[Entry] = []
    for message in messages:
        found = message_entries(message)
        if found and found[0].kind == "you" and out and out[-1].kind != "you":
            out.append(Entry("turn", ""))
        out += found
    if out and not busy:
        out.append(Entry("turn", ""))
    return tuple(out)


def permission(asked: Json) -> Permission:
    """A permission request of the daemon as a prompt to answer with y or n."""
    meta = asked.get("metadata") or {}
    what = meta.get("command") or meta.get("path") or asked.get("permission") or ""
    return Permission(asked["id"], meta.get("toolName") or "a tool", "", {"command": what})


def served_elsewhere(cards: list[Json]) -> set[str]:
    """The agents' own ids of the sessions that another lane serves."""
    out: set[str] = set()
    for c in cards:
        if any(str(i.get("url", "")).startswith(ELSEWHERE)
               for i in c.get("supportedInterfaces") or [] if isinstance(i, dict)):
            x = c.get("x-fleet") or {}
            out.add(str(x.get("session") or ""))
            out |= {Path(r.get("address", "")).stem for r in x.get("read") or []
                    if isinstance(r, dict)}
    return out - {""}


class AcpLane(Lane):
    kind = "acp"  # a row says which agent, as its harness
    name = "acp"
    can = frozenset({"interrupt", "answer", "rename"})

    def __init__(self, url: str = URL, password: Callable[[str], str] = saved_password,
                 transport: httpx.BaseTransport | None = None,
                 clock: Callable[[], float] = time.time, state: Path | None = None) -> None:
        """*state*: the file that keeps which sessions were left, for the next start."""
        self.daemon, self.password, self.clock = url, password, clock
        self.http = httpx.Client(base_url=url, transport=transport, timeout=15)
        self.host = _host(url)
        self.auth: httpx.BasicAuth | None = None
        self.sessions: dict[str, Session] = {}  # row id → session, as last listed
        self.elsewhere: set[str] = set()  # agents' own ids
        self.censused = False
        self.waiting: dict[str, dict[str, Permission]] = {}  # row id → open prompts
        self.ended: dict[str, str] = {}  # row id → how its last turn ended, as `status_of`
        self.known: dict[str, dict[str, Json]] = {}  # row id → message id → message
        self.renames: dict[str, bool] = {}  # agent → whether it renames sessions
        self.state = state
        self.left = self._load_left()  # row id → when you left it, epoch seconds
        self.failed: list[str] = []
        self.said: list[str] = []

    # --- the daemon -------------------------------------------------------------

    def _call(self, method: str, path: str, body: Any = None, timeout: float = 15,
              **params: Any) -> Any:
        """One request; its decoded answer. Raises LookupError without a password, OSError with
        what the daemon says when it refuses, httpx.HTTPError when it does not answer."""
        if self.auth is None:
            self.auth = httpx.BasicAuth(USER, self.password(self.daemon))
        r = self.http.request(method, path, json=body, auth=self.auth, params=params or None,
                              timeout=timeout)
        if r.status_code == 401:
            self.auth = None  # read again: it may have been changed
            raise OSError("it refuses the password: run `remote-agent login`")
        if r.is_success:
            return r.json() if r.content else None
        try:
            detail = r.json()["error"]
        except (ValueError, LookupError, TypeError):
            detail = "the daemon is down" if r.status_code in (502, 503, 504) else r.text[:200]
        raise OSError(f"HTTP {r.status_code}: {detail}")

    # --- the list ---------------------------------------------------------------

    def _listed(self) -> dict[str, Session]:
        since = self.clock() - RECENT
        return {sid: s for sid, s in list(self.sessions.items())
                if s.id not in self.elsewhere and not self._is_left(s)
                and (s.busy or sid in self.waiting or s.used >= since)}

    def _is_left(self, s: Session) -> bool:
        """Whether you left *s* and nothing has used it since."""
        if (at := self.left.get(s.row_id)) is None:
            return False
        used = self.clock() if s.busy or self.waiting.get(s.row_id) else s.used
        return used <= at + LEFT_GRACE

    def _load_left(self) -> dict[str, float]:
        try:
            kept = json.loads(self.state.read_text()) if self.state is not None else {}
            return {str(k): float(at) for k, at in kept.items()}
        except (OSError, ValueError, TypeError, AttributeError):
            return {}

    def _leave(self, s: Session) -> None:
        """Stop the turn of *s*, if one runs, and list it no more until it is used again. The daemon
        has no request that only ends a session: its DELETE also hides it for good."""
        status = self._call("GET", f"/v1/agents/{quote(s.agent, safe='')}/session/status")
        if _busy(status.get(s.id)) or self.waiting.get(s.row_id):
            self.interrupt(s.row_id)
        now = self.clock()
        # one left longer ago than RECENT is not listed anyway
        self.left = {k: at for k, at in self.left.items() if at >= now - RECENT} | {s.row_id: now}
        self.waiting = {k: p for k, p in self.waiting.items() if k != s.row_id}
        self.sessions = self.sessions | {s.row_id: replace(s, busy=False)}
        if self.state is not None:
            try:
                self.state.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.state.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.left))
                tmp.replace(self.state)
            except OSError:
                pass  # it is listed again at the next start

    def has(self, sid: str) -> bool:
        return sid in self._listed()

    def rows(self, archived: bool = False) -> list[SessionRow]:
        return [] if archived else [self._row(s) for s in self._listed().values()]

    def _row(self, s: Session) -> SessionRow:
        status = ("requires_action" if self.waiting.get(s.row_id) else "running" if s.busy
                  else self.ended.get(s.row_id, "idle"))
        return SessionRow(
            id=s.row_id, title=s.title or s.id, connected=True, archived=False,
            worker_status=status, bucket="completed", summary=f"{s.agent} · {s.cwd}",
            last_event_at=_iso(s.used), context_pct=None, created_at=_iso(s.created),
            host=self.host, harness=s.agent)

    def feed(self, cards: list[Json], confirmed: bool = True,
             panes: Mapping[str, Pane] | None = None) -> None:
        self.elsewhere, self.censused = served_elsewhere(cards), confirmed

    def refresh(self) -> list[str]:
        """What failed at the last `refresh_activity`, which asks the daemon: it may be slow, and
        the lists of the other lanes wait for this."""
        new = [x for x in self.failed if x not in self.said]
        self.said = self.failed
        return new

    def refresh_activity(self) -> bool:
        before = self.rows()
        try:
            running = {a["id"]: a for a in self._call("GET", "/v1/machine")["agents"]}
        except (OSError, LookupError, ValueError, TypeError, httpx.HTTPError) as err:
            self.failed = [f"harness-remote on {self.host}: {err or type(err).__name__}"]
            return False
        self.renames = {name: bool((a.get("capabilities") or {}).get("sessionRename"))
                        for name, a in running.items()}
        agents = [name for name, a in running.items() if a.get("state") == "available"
                  or (name in AGENTS and a.get("state") != "unavailable")]
        with ThreadPoolExecutor(max_workers=4) as pool:
            looks = dict(zip(agents, pool.map(self._look, agents), strict=True))
        found: dict[str, Session] = {}
        waiting: dict[str, dict[str, Permission]] = {}
        failed = []
        for agent, look in looks.items():
            if isinstance(look, str):  # keep what is known of it
                failed.append(f"{agent} on {self.host}: {look}")
                found |= {k: s for k, s in self.sessions.items() if s.agent == agent}
                waiting |= {k: p for k, p in self.waiting.items()
                            if k in self.sessions and self.sessions[k].agent == agent}
            else:
                found |= look[0]
                waiting |= look[1]
        over = [s for sid, s in found.items() if not s.busy
                and (old := self.sessions.get(sid)) is not None and old.busy]
        self.sessions, self.waiting, self.failed = found, waiting, failed
        for s in over:  # does it ask you something?
            try:
                self._load(s)
            except (OSError, ValueError, httpx.HTTPError):
                self.ended.pop(s.row_id, None)
        return self.rows() != before

    def _look(self, agent: str) -> tuple[dict[str, Session], dict[str, dict[str, Permission]]] | str:
        """The sessions of *agent* and their open prompts, or what failed."""
        base = f"/v1/agents/{quote(agent, safe='')}"
        try:
            sessions = [
                Session(agent, d["id"], d.get("title") or "", d.get("directory") or "",
                        d["time"]["updated"] / 1000, d["time"]["created"] / 1000,
                        _busy(d.get("status")))
                for d in self._call("GET", f"{base}/session")
                if not d.get("external")]  # run by another client
            waiting = self._prompts(agent)
        except (OSError, LookupError, ValueError, TypeError, httpx.HTTPError) as err:
            return str(err) or type(err).__name__
        return {s.row_id: s for s in sessions}, waiting

    def _prompts(self, agent: str) -> dict[str, dict[str, Permission]]:
        out: dict[str, dict[str, Permission]] = {}
        for asked in self._call("GET", f"/v1/agents/{quote(agent, safe='')}/permission"):
            out.setdefault(f"acp-{agent}-{asked['sessionID']}", {})[asked["id"]] = permission(asked)
        return out

    # --- one session --------------------------------------------------------------

    def _session(self, sid: str) -> Session:
        if (s := self.sessions.get(sid)) is None:
            raise LookupError("this session is no longer listed")
        return s

    def _load(self, s: Session) -> tuple[Entry, ...]:
        """The transcript of *s*, from the last `PAGE` messages and those read before."""
        page = {m["info"]["id"]: m for m in self._call("GET", f"{s.path}/message", timeout=60,
                                                       limit=PAGE)}
        known = self.known.get(s.row_id, {})
        first = next(iter(page), None)
        if first in known:  # what came before this page
            ids = list(known)
            page = {k: known[k] for k in ids[:ids.index(first)]} | page
        self.known[s.row_id] = page
        entries = transcript(list(page.values()), s.busy)
        if not s.busy:
            self.ended[s.row_id] = status_of(list(entries))
        return entries

    def read(self, sid: str, shown: Reading | None = None) -> Reading:
        s = self._session(sid)
        # before the transcript, so that a turn seen over is shown whole
        status = self._call("GET", f"/v1/agents/{quote(s.agent, safe='')}/session/status")
        s = replace(s, busy=_busy(status.get(s.id)))
        prompts = self._prompts(s.agent).get(sid, {})
        entries = self._load(s)
        if shown is not None and shown.entries == entries and shown.pending == prompts:
            return shown
        return Reading(entries, prompts)

    def needs_census(self, sid: str) -> bool:
        """Until a census says so, another process may be running the session."""
        return not self.censused

    def send(self, sid: str, text: str) -> Sent:
        if not self.has(sid):
            raise NotSent("another lane serves this session: send to its other row")
        s = self._session(sid)
        if text.strip() in LEAVE:
            self._leave(s)
            return Sent(echoed=False, left=True)
        try:
            self._call("POST", f"{s.path}/prompt_async", timeout=60,
                       body={"parts": [{"type": "text", "text": text}]})
        except httpx.ConnectError:
            raise
        except httpx.TransportError as err:
            raise NotSent(f"no answer from harness-remote on {self.host}", maybe=True) from err
        self.ended.pop(sid, None)
        self.sessions = self.sessions | {sid: replace(s, busy=True, used=self.clock())}
        return Sent()

    def interrupt(self, sid: str) -> None:
        self._call("POST", f"{self._session(sid).path}/abort", body={})

    def answer(self, sid: str, perm: Permission, response: Json) -> None:
        """The protocol has no place for the reason of a refusal: it is not sent."""
        reply = "once" if response.get("behavior") == "allow" else "reject"
        agent = quote(self._session(sid).agent, safe="")
        if self._call("POST", f"/v1/agents/{agent}/permission/{quote(perm.request_id, safe='')}"
                              "/reply", body={"reply": reply}) is False:
            raise OSError("this prompt is no longer open")

    def refusal(self, sid: str, operation: str) -> str:
        s = self.sessions.get(sid)
        if operation == "rename" and s is not None and not self.renames.get(s.agent):
            return f"{s.agent} session: it cannot be renamed over ACP"
        return super().refusal(sid, operation)

    def rename(self, sid: str, title: str) -> None:
        if why := self.refusal(sid, "rename"):
            raise Refused(why)
        s = self._session(sid)
        self._call("PATCH", s.path, body={"title": title})
        self.sessions = self.sessions | {sid: replace(s, title=title)}
