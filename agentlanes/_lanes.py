"""Native lanes to other harnesses: one per harness, each on what that harness itself speaks.

A lane lists the live sessions of its harness as rows to list beside the Claude ones,
reads a session's transcript from the file the harness writes, and delivers a message over the
harness's own channel. Nothing here is a protocol of ours: the Codex lane reads the rollout file
and runs `codex queue`, the agentknit lane reads the session journal and talks to the control
socket. `PROTOCOL.md` is the reference of what is spoken on each.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from . import _bridge
from ._base import Lane, NotSent, Reading, Sent
from ._hosts import Run, on_host
from ._model import LEAVE, Entry, SessionRow, _clip, asks_you, security_level, tool_summary
from ._tmux import Pane, pane_of

Json = dict[str, Any]
CODEX_QUEUE_SCHEME = "codex-queue://"
CODEX_ROLLOUT_MEANS = "codex-rollout"
JOURNAL_MEANS = "agentknit-journal"
CONTROL_SCHEME = "agentknit-control://"
TAIL = 256 * 1024  # bytes of a transcript file read per poll


@dataclass(frozen=True)
class Target:
    """One session of another harness, as the census cards give it."""

    id: str  # row id: `codex-<thread uuid>`, `agentknit-<session id>`
    title: str
    host: str
    cwd: str
    thread: str  # what the harness's channel takes: Codex thread uuid, agentknit session id
    journal: str = ""  # transcript file on `host`; "" when the card gives none
    control: str = ""  # agentknit control socket's path on `host`; "" when the session has none
    pane: Pane | None = None  # its tmux pane, when the card lists one
    started_at: str = ""
    model: str = ""
    security: str = ""  # as `SessionRow.security`


def _row(t: Target, kind: str, confirmed: bool = True) -> SessionRow:
    """A lane session as a row: live, never archived, its harness in the summary."""
    return SessionRow(
        id=t.id, title=t.title, connected=True, archived=False, worker_status="running",
        bucket="completed", summary=f"{kind} · {t.cwd}", last_event_at="", context_pct=None,
        created_at=t.started_at, host=t.host, model=t.model, harness=kind, confirmed=confirmed,
        # one remembered may have been started again since, outside its sandbox
        security=t.security if confirmed else "")


def _tail(run: Run, host: str, here: str, path: str) -> str:
    """Last TAIL bytes of *path* on *host*; "" when it is gone. Raises OSError / SubprocessError."""
    try:
        return run(on_host(host, shlex.join(["tail", "-c", str(TAIL), path]), here))
    except subprocess.CalledProcessError as err:
        if err.returncode == 1 and "No such file" in (err.stderr or ""):
            return ""
        raise


def _lines(text: str) -> list[str]:
    """Complete lines of a tailed file: the first may be cut, the last is usually empty."""
    lines = text.split("\n")
    if len(lines) > 1 and not lines[0].startswith("{"):  # cut by the tail: not a whole record
        lines = lines[1:]
    return [ln for ln in lines if ln]


def _texts(content: Any, kinds: tuple[str, ...]) -> str:
    if not isinstance(content, list):
        return ""
    return "\n".join(b.get("text", "") for b in content
                     if isinstance(b, dict) and b.get("type") in kinds)


def _typed(p: Json) -> bool:
    """Whether a `user` message of a rollout is what the operator typed. Codex also writes its
    own instructions as messages of that role, marked in `content_item_kinds`
    (`agents_md.instructions`, `environments.environment_context`); what was typed is
    `user.text`. A rollout older than the mark has no kinds: its user messages are shown."""
    meta = p.get("internal_chat_message_metadata_passthrough")
    kinds = meta.get("content_item_kinds") if isinstance(meta, dict) else None
    return not kinds or "user.text" in kinds


# --- Codex ----------------------------------------------------------------------

def codex_entries(lines: list[str]) -> list[Entry]:
    """Transcript entries from rollout lines: `response_item` records (`message`,
    `function_call`, `custom_tool_call` and their outputs) and the events that end a turn."""
    out: list[Entry] = []
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        p = r.get("payload") if isinstance(r.get("payload"), dict) else {}
        t = p.get("type")
        if r.get("type") == "response_item" and t == "message":
            role = p.get("role")
            text = _texts(p.get("content"), ("input_text", "output_text"))
            if role == "user" and text.strip() and _typed(p):
                out.append(Entry("you", text))
            elif role == "assistant" and text.strip():
                out.append(Entry("assistant", text))
        elif r.get("type") == "response_item" and t in ("function_call", "custom_tool_call"):
            raw = p.get("arguments") if t == "function_call" else p.get("input")
            out.append(Entry("tool", _clip(raw if isinstance(raw, str) else json.dumps(raw)),
                             who=p.get("name") or ""))
        elif r.get("type") == "response_item" and t in ("function_call_output",
                                                        "custom_tool_call_output"):
            raw = p.get("output")
            text = _texts(raw, ("input_text", "output_text")) if isinstance(raw, list) else str(raw)
            out.append(Entry("result", _clip(text, 3)))
        elif r.get("type") == "event_msg" and t in ("task_complete", "turn_aborted"):
            out.append(Entry("turn", ""))
    return out


# Runs on the session's host: the real Codex CLI as `wake.codex_exe` finds it there (beside
# `agents.py` on every fleet host), then `codex queue`. Looked for on the host, never here: the
# paths found on this machine exist on no other one. WAKE_CODEX (a command line)
# overrides, as it does for `wake`.
CODEX_QUEUE_SCRIPT = (
    "import os,shlex,subprocess,sys\n"
    "exe=shlex.split(os.environ['WAKE_CODEX']) if os.environ.get('WAKE_CODEX') else None\n"
    "if exe is None:\n"
    "    sys.path.insert(0,os.path.dirname(os.path.realpath(sys.argv[1])))\n"
    "    import wake\n"
    "    exe=wake.codex_exe()\n"
    "    if exe is None:\n"
    "        sys.exit('codex not installed')\n"
    "sys.exit(subprocess.run([*exe,'queue','--thread',sys.argv[2],'--message',sys.argv[3],'--resume'],"
    "stdin=subprocess.DEVNULL).returncode)\n"
)


def codex_targets(cards: list[Json]) -> dict[str, Target]:
    """A `codex-<thread>` target for every card with a `codex-queue` interface."""
    out: dict[str, Target] = {}
    for c in cards:
        x = c.get("x-fleet") or {}
        urls = [i.get("url", "") for i in c.get("supportedInterfaces") or []]
        q = next((u for u in urls if u.startswith(CODEX_QUEUE_SCHEME)), None)
        if q is None:
            continue
        thread = q.removeprefix(CODEX_QUEUE_SCHEME).rpartition("/")[2]
        if not thread:
            continue
        rollout = next((r.get("address", "") for r in x.get("read") or []
                        if r.get("means") == CODEX_ROLLOUT_MEANS), "")
        if not rollout:
            continue  # a card without its rollout file can be neither read nor told apart
        out[f"codex-{thread}"] = Target(
            id=f"codex-{thread}", title=c.get("name") or thread, host=x.get("host") or "",
            cwd=x.get("cwd") or "", thread=thread, journal=rollout,
            pane=next((p for u in urls if (p := pane_of(u))), None),
            started_at=x.get("started_at") or "", model=x.get("model") or "",
            security=security_level(x))
    return out


class FileLane(Lane):
    """A lane to a harness that lists its sessions in the census and writes each one's transcript
    to a file on its host. A subclass says which cards are its own (`_targets`), what the lines of
    the file mean (`_entries`; a `turn` entry ends a turn), and how to `send`."""

    def __init__(self, run: Run, here: str) -> None:
        self.run, self.here = run, here
        self.targets: dict[str, Target] = {}
        self.confirmed = True
        self.seen: dict[str, Seen] = {}  # row id → what its transcript last showed

    def has(self, sid: str) -> bool:
        return sid in self.targets

    def feed(self, cards: list[Json], confirmed: bool = True,
             panes: Mapping[str, Pane] | None = None) -> None:
        self.targets, self.confirmed = self._targets(cards), confirmed

    def _check_confirmed(self, sid: str) -> None:
        """Before a send: `codex queue --resume` would start a session that has ended."""
        if not self.confirmed:
            raise LookupError(f"{sid} is from the last start's census: send once this one is done")

    def _targets(self, cards: list[Json]) -> dict[str, Target]:
        raise NotImplementedError

    def rows(self, archived: bool = False) -> list[SessionRow]:
        if archived:
            return []
        rows = [_row(t, self.kind, self.confirmed) for t in self.targets.values()]
        return [replace(r, last_event_at=s.at, worker_status=s.status)
                if (s := self.seen.get(r.id)) else r for r in rows]

    def refresh_activity(self) -> bool:
        seen = look([self], dict(self.seen))
        if seen == self.seen:
            return False
        self.seen = seen
        return True

    def read(self, sid: str, shown: Reading | None = None) -> Reading:
        return Reading(tuple(self.transcript(sid)))

    def transcript(self, sid: str) -> list[Entry]:
        """The entries of the end of its file, whole each time: no line is ever missed."""
        t = self.targets.get(sid)
        if t is None or not t.journal:
            return []
        if _bridge.bridged(t.host, self.here):
            return self.entries(str(self.bridge_read(t).get("tail") or ""))
        return self.entries(_tail(self.run, t.host, self.here, t.journal))

    def bridge_read(self, t: Target, since: float = 0) -> Json:
        """*t*'s transcript on a host behind the bridge: `at`, when it was last written (epoch s;
        0 when it is gone), and its `tail` unless that is *since*. Raises OSError."""
        return _bridge.request(t.host, {"op": "read", "harness": self.kind, "session": t.thread,
                                        "since": since})

    def entries(self, text: str) -> list[Entry]:
        """The transcript entries of the end of a file."""
        return self._entries(_lines(text))

    def _entries(self, lines: list[str]) -> list[Entry]:
        raise NotImplementedError


class CodexLane(FileLane):
    """Codex sessions: the rollout file to read, `codex queue` to send."""

    kind = "codex"

    def _targets(self, cards: list[Json]) -> dict[str, Target]:
        return codex_targets(cards)

    def _entries(self, lines: list[str]) -> list[Entry]:
        return codex_entries(lines)

    def send(self, sid: str, text: str) -> Sent:
        self._check_confirmed(sid)
        t = self.targets.get(sid)
        if t is None:
            raise LookupError(f"{sid} is not a Codex session of the last census")
        self.run(on_host(t.host, shlex.join(
            ["python3", "-c", CODEX_QUEUE_SCRIPT, str(Path.home() / "bin" / "agents.py"),
             t.thread, text]), self.here))
        return Sent()


# --- agentknit -------------------------------------------------------------------

def agentknit_entries(lines: list[str]) -> list[Entry]:
    """Transcript entries from journal lines: `turn_start`, `message`, `tool_start`,
    `tool_end`, `turn_end`."""
    out: list[Entry] = []
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        t = r.get("type")
        if t == "turn_start":
            out.append(Entry("you", r.get("task") or ""))
        elif t == "message" and isinstance(r.get("msg"), dict):
            m = r["msg"]
            # the text is a plain string in a live journal, a list of blocks in a request's shape
            raw = m.get("content")
            text = raw if isinstance(raw, str) else _texts(raw, ("text",))
            if m.get("role") == "assistant" and text.strip():
                out.append(Entry("assistant", text))
        elif t == "tool_start":
            args = r.get("args")
            out.append(Entry("tool", _clip(tool_summary(args) if isinstance(args, dict)
                                           else str(args)), who=r.get("name") or ""))
        elif t == "tool_end":
            out.append(Entry("result", _clip(str(r.get("result") or ""), 3)))
        elif t == "turn_end":
            out.append(Entry("turn", ""))
    return out


def agentknit_model(x: Json) -> str:
    """The model in a card's `x-fleet`: the census names it `backend`, "unknown" when the
    session's record has none."""
    model = x.get("model") or x.get("backend") or ""
    return "" if model == "unknown" else str(model)


def agentknit_targets(cards: list[Json]) -> dict[str, Target]:
    """An `agentknit-<sid>` target for every card with an `agentknit-control` interface."""
    out: dict[str, Target] = {}
    for c in cards:
        x = c.get("x-fleet") or {}
        urls = [i.get("url", "") for i in c.get("supportedInterfaces") or []
                if isinstance(i, dict)]
        ctl = next((u for u in urls if u.startswith(CONTROL_SCHEME)), None)
        if ctl is None:
            continue
        # `agentknit-control://host/user/<socket path>`: the URL's path is `/user/<socket path>`
        # (the socket's path starts with `/`, so the two stand back to back), and the socket's
        # last segment names the session (`<sid>_control.sock`, or `control.sock` in a session
        # dir: then the card's own `session` says which)
        user, _, path = unquote(urlsplit(ctl).path).lstrip("/").partition("/")
        control = path if user and path.startswith("/") else ""
        sid = (x.get("session") or path.rpartition("/")[2].removesuffix("_control.sock"))
        reads = [r for r in x.get("read") or [] if isinstance(r, dict)]
        journal = next((r.get("address", "") for r in reads
                        if r.get("means") == JOURNAL_MEANS), "")
        if not control or not sid:
            continue
        out[f"agentknit-{sid}"] = Target(
            id=f"agentknit-{sid}", title=c.get("name") or sid, host=x.get("host") or "",
            cwd=x.get("cwd") or "", thread=sid, journal=journal, control=control,
            pane=next((p for u in urls if (p := pane_of(u))), None),
            started_at=x.get("started_at") or "", model=agentknit_model(x),
            security=security_level(x))
    return out


# One request line to a control socket, its reply line back. Runs on the session's host.
CONTROL_SCRIPT = (
    "import json,socket,sys\n"
    "s=socket.socket(socket.AF_UNIX)\n"
    "s.settimeout(10)\n"
    "s.connect(sys.argv[1])\n"
    "s.sendall((json.dumps(json.loads(sys.argv[2]))+'\\n').encode())\n"
    "print(s.makefile('rb').readline().decode())\n"
)


# Asks the session behind a control socket to exit and waits for it: "gone" once nothing answers
# there; "busy" when a turn runs, after which it exits; "ignored" when it is idle and still there
# at the end. Else the server's refusal. One script, not one ssh per question.
STOP_SCRIPT = (
    "import json,socket,sys,time\n"
    "def ask(cmd):\n"
    "    with socket.socket(socket.AF_UNIX) as s:\n"
    "        s.settimeout(5)\n"
    "        s.connect(sys.argv[1])\n"
    "        s.sendall((json.dumps({'cmd':cmd})+'\\n').encode())\n"
    "        return json.loads(s.makefile('rb').readline() or b'{}')\n"
    "said=ask('stop')\n"
    "if said.get('ok') is True:\n"
    "    said={'ok':True,'state':'ignored'}\n"
    "    end=time.monotonic()+float(sys.argv[2])\n"
    "    while time.monotonic()<end:\n"
    "        try:\n"
    "            now=ask('status')\n"
    "        except (ConnectionRefusedError,FileNotFoundError):\n"
    "            said['state']='gone'\n"
    "            break\n"
    "        except OSError:\n"
    "            now={}\n"
    "        if now.get('busy'):\n"
    "            said['state']='busy'\n"
    "            break\n"
    "        time.sleep(.2)\n"
    "print(json.dumps(said))\n"
)
STOP_WAIT = 8  # seconds an idle session has to exit: it looks for the request twice a second


def control_request(run: Run, host: str, here: str, path: str, request: Json) -> Json:
    """One *request* to the control socket at *path* on *host*; its reply as a dict."""
    argv = ["python3", "-c", CONTROL_SCRIPT, path, json.dumps(request)]
    reply: Json = json.loads(run(on_host(host, shlex.join(argv), here)))
    return reply


class AgentknitLane(FileLane):
    """agentknit sessions: the journal to read, the control socket to send and to end one."""

    kind = "agentknit"

    def __init__(self, run: Run, here: str) -> None:
        super().__init__(run, here)
        self.left: dict[str, str] = {}  # row id → start time of a session that `/exit` ended

    def _targets(self, cards: list[Json]) -> dict[str, Target]:
        """Without those that `/exit` ended: a census that began before still has them. One resumed
        since has the same id and another start time."""
        found = agentknit_targets(cards)
        self.left = {sid: at for sid, at in self.left.items()
                     if sid in found and found[sid].started_at == at}
        return {sid: t for sid, t in found.items() if sid not in self.left}

    def _leave(self, t: Target) -> Sent:
        """End the session of *t*, once its turn is over if one runs."""
        argv = ["python3", "-c", STOP_SCRIPT, t.control, str(STOP_WAIT)]
        reply: Json = json.loads(self.run(on_host(t.host, shlex.join(argv), self.here)))
        if reply.get("ok") is not True:
            raise OSError(f"control socket: {reply.get('error') or reply}")
        if reply.get("state") == "busy":
            return Sent(echoed=False, note=f"👋 {t.title} exits once its turn is over")
        if reply.get("state") != "gone":
            raise NotSent("it was asked to exit and is still there: its program is too old to "
                          "act on that, exit it in its terminal")
        self.left[t.id] = t.started_at
        self.targets = {sid: x for sid, x in self.targets.items() if sid != t.id}
        return Sent(echoed=False, left=True, note="it has exited")

    def _entries(self, lines: list[str]) -> list[Entry]:
        return agentknit_entries(lines)

    def send(self, sid: str, text: str) -> Sent:
        self._check_confirmed(sid)
        t = self.targets.get(sid)
        if t is None:
            raise LookupError(f"{sid} is not an agentknit session of the last census")
        if not t.control:
            raise LookupError(f"{sid} has no control socket")
        if text.strip() in LEAVE:
            return self._leave(t)
        reply = control_request(self.run, t.host, self.here, t.control,
                                {"cmd": "send", "message": text})
        if reply.get("ok") is not True:
            raise OSError(f"control socket: {reply.get('error') or reply}")
        return Sent()


# --- latest activity ---------------------------------------------------------------

def last_activity(run: Run, here: str, targets: Iterable[Target]) -> dict[str, str]:
    """Row id → ISO time its transcript file was last written: a harness appends to it at each
    step of a turn. One command per host, in parallel; a session whose host does not answer, or
    whose file is gone, is left out."""
    by_host: dict[str, dict[str, str]] = {}  # host → transcript path → row id
    for t in targets:
        if t.journal:
            by_host.setdefault(t.host, {})[t.journal] = t.id

    def ask(host: str) -> dict[str, str]:
        ids = by_host[host]
        # `; true`: one missing file must not lose the times of the others
        # `%.Y`, not `%Y`: a write in the same second as a look would go unseen
        script = shlex.join(["stat", "-c", "%.Y %n", "--", *ids]) + " 2>/dev/null; true"
        try:
            out = run(on_host(host, script, here))
        except (OSError, subprocess.SubprocessError):
            return {}
        found = (line.partition(" ") for line in out.splitlines())
        return {ids[path]: datetime.fromtimestamp(float(at), UTC).isoformat()
                for at, _, path in found if path in ids}

    with ThreadPoolExecutor(max_workers=8) as pool:
        return {sid: at for times in pool.map(ask, by_host) for sid, at in times.items()}


@dataclass(frozen=True)
class Seen:
    """What a lane session's transcript file last showed."""

    at: str  # ISO time of its latest activity
    status: str  # as `SessionRow.worker_status`: running, idle, requires_action
    mtime: float = 0  # the same time as the bridge gave it, to ask only for what is newer


def status_of(entries: list[Entry]) -> str:
    """`running` until the turn ends; then `requires_action` when that turn's last message asks
    a question with an id (`asks_you`), else `idle`."""
    if not entries or entries[-1].kind != "turn":
        return "running"
    for e in reversed(entries[:-1]):
        if e.kind in ("turn", "you"):  # the turn before, or your message: this one said nothing
            break
        if e.kind == "assistant":
            return "requires_action" if asks_you(e.text) else "idle"
    return "idle"


def _look_far(lane: FileLane, t: Target, seen: Seen | None) -> Seen | None:
    """`look` at one session of a host behind the bridge, which says both things at once."""
    try:
        said = lane.bridge_read(t, seen.mtime if seen else 0)
        mtime = float(said.get("at") or 0)
    except (OSError, ValueError):
        return seen
    if not mtime or "tail" not in said:
        return seen
    return Seen(datetime.fromtimestamp(mtime, UTC).isoformat(),
                status_of(lane.entries(str(said["tail"]))), mtime)


def look(lanes: Iterable[FileLane], known: Mapping[str, Seen]) -> dict[str, Seen]:
    """What every lane session shows now. A transcript is read only when it was written to since
    *known*; a session that cannot be read now keeps what is known of it."""
    owner = {sid: (lane, t) for lane in lanes for sid, t in list(lane.targets.items())}
    if not owner:
        return {}
    lane = next(iter(owner.values()))[0]
    far = {sid for sid, (_, t) in owner.items() if _bridge.bridged(t.host, lane.here)}
    times = last_activity(lane.run, lane.here,
                          [t for sid, (_, t) in owner.items() if sid not in far])

    def one(sid: str) -> Seen | None:
        seen, at = known.get(sid), times.get(sid)
        if sid in far:
            return _look_far(*owner[sid], seen)
        if at is None or (seen is not None and seen.at == at):
            return seen
        try:
            return Seen(at, status_of(owner[sid][0].transcript(sid)))
        except (OSError, ValueError, subprocess.SubprocessError):
            return seen or Seen(at, "running")

    with ThreadPoolExecutor(max_workers=8) as pool:
        return {sid: s for sid, s in zip(owner, pool.map(one, owner), strict=True) if s}
