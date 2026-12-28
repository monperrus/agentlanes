"""Start a stopped Remote Control session again: `claude --resume` in a new tmux session,
on the host and in the directory it last ran in.

The API keeps neither (a worker's `init` event has `cwd: ""`), so the origin of a session
comes from the fleet census while it runs (its card has host, cwd and transcript), kept in
a state file, and otherwise from its transcript: Claude Code writes a
`{"type":"bridge-session","bridgeSessionId":"cse_…"}` line into
`~/.claude/projects/<dir>/<local id>.jsonl`, found by a grep on every fleet host.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import socket
import subprocess
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from . import _bridge, _ssh, _tmux, _unattached

STATE = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) \
    / "ccremote-tui" / "origins.json"
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ClearAllForwardings=yes"]
# Claude Code's identity variables (agent-fleet fleet.json claude_session_env): a claude that
# inherits them takes itself for a child session and saves no transcript.
SESSION_ENV = ("AI_AGENT", "CLAUDECODE", "CLAUDE_CODE_BRIDGE_SESSION_ID",
               "CLAUDE_CODE_CHILD_NOTES_DIR", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_ENTRYPOINT",
               "CLAUDE_CODE_EXECPATH", "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN",
               "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_SESSION_ID", "CLAUDE_EFFORT",
               "CLAUDE_PID")
Run = Callable[[list[str]], str]  # argv → stdout; raises OSError / SubprocessError


@dataclass(frozen=True)
class Origin:
    host: str
    cwd: str
    session: str  # Claude Code's local session id: the transcript's file name, what --resume takes
    config: str = ""  # the config dir holding the transcript (CLAUDE_CONFIG_DIR); "" = ~/.claude


def config_of(transcript: str) -> str:
    """`/home/m/.claude-work/projects/-r/x.jsonl` → `/home/m/.claude-work`; "" for ~/.claude."""
    head, sep, _ = transcript.partition("/projects/")
    return "" if not sep or Path(head).name == ".claude" else head


def origins_from_cards(cards: list[dict[str, Any]]) -> dict[str, Origin]:
    """`cse_<id>` → Origin, for every census card with a Remote Control interface, a host
    and a cwd. The local id is the transcript's file name when the card reads one (a
    forked session's `session` is not the file --resume finds)."""
    out: dict[str, Origin] = {}
    for c in cards:
        urls = [i.get("url", "") for i in c.get("supportedInterfaces") or []]
        rc = next((u for u in urls if u.startswith(_tmux.RC_SCHEME)), None)
        x = c.get("x-fleet") or {}
        files = [r.get("address", "") for r in x.get("read") or []
                 if r.get("means") == "claude-transcript"]
        session = Path(files[0]).stem if files else x.get("session", "")
        if rc and x.get("host") and x.get("cwd") and session:
            out["cse_" + rc.removeprefix(_tmux.RC_SCHEME)] = Origin(
                x["host"], x["cwd"], session, config_of(files[0]) if files else "")
    return out


def _check_cse(cse: str) -> None:
    if not re.fullmatch(r"cse_\w+", cse):
        raise ValueError(f"not a session id: {cse!r}")


def find_script(cse: str) -> str:
    """Shell that prints `<local id>\\t<cwd>\\t<config dir>` of the transcript bound to
    *cse* in any config dir (`~/.claude*/projects`), or nothing. The cwd is the transcript's
    first one: the directory claude started in, whose project folder --resume reads. The
    config dir is empty for ~/.claude."""
    _check_cse(cse)
    pat = shlex.quote(f'"bridgeSessionId":"{cse}"')
    return (f'f=$(grep -rlF --include="*.jsonl" {pat} "$HOME"/.claude*/projects 2>/dev/null '
            '| head -n1); [ -n "$f" ] || exit 0; '
            """cwd=$(grep -o '"cwd":"[^"]*"' "$f" | head -n1 | cut -d'"' -f4); """
            'd=${f%/projects/*}; [ "$d" = "$HOME/.claude" ] && d=""; '
            r'printf "%s\t%s\t%s\n" "$(basename "$f" .jsonl)" "$cwd" "$d"')


def on_host(host: str, script: str, here: str) -> list[str]:
    """The command that runs *script* on *host*. For a host behind the bridge, which has no such
    operation, one that says so and fails as an ssh that did not get through."""
    if host == here:
        return ["sh", "-c", script]
    if _bridge.bridged(host, here):
        said = f"{host} is not reachable from {here}, only its panes are"
        return ["sh", "-c", f"echo {shlex.quote(said)} >&2; exit 255"]
    return [*SSH, _ssh.target(host), script]


def parse_found(host: str, out: str) -> Origin | None:
    line = out.strip("\n").splitlines()[0] if out.strip() else ""
    session, cwd, config = (line.split("\t") + ["", ""])[:3]
    return Origin(host, cwd, session, config) if session and cwd else None


def tmux_name(title: str, now: datetime) -> str:
    """`emotions-1432`: the title as a tmux session name (no `.` or `:`), plus the time."""
    base = re.sub(r"[^A-Za-z0-9_-]+", "-", title).strip("-")[:30] or "claude"
    return f"{base}-{now:%H%M}"


WRONG_ACCOUNT = 4  # exit status of start_script when the dir's login does not own the session
# The claude.ai account a `.claude.json` (argv[1]) is logged in as (oauthAccount).
_ACCOUNT_PY = ("import json, sys; d = json.load(open(sys.argv[1])); "
               "print((d.get('oauthAccount') or {}).get('accountUuid', ''))")


def start_script(cse: str, origin: Origin, title: str, name: str) -> str:
    """`tmux new-session` running `claude --resume` in a login shell (PATH as in a terminal),
    under the config dir holding the transcript (CLAUDE_CONFIG_DIR; for ~/.claude, set where
    it holds a .claude.json, else unset: Claude Code then uses ~/.claude.json),
    with the identity of any Claude session around unset.

    Only when that config dir is logged in as the account that owns the session
    (`ownerAccountUuid` of the transcript's line bound to *cse*; a resume under another
    account appends a line of its own, bound to its new session): logged in as another one,
    the resumed conversation becomes a Remote Control session of that account, not this one.
    Else exits WRONG_ACCOUNT, saying so on stderr."""
    _check_cse(cse)
    claude = shlex.join(["claude", "--resume", origin.session, "--remote-control", title,
                         "--dangerously-skip-permissions"])
    env = [x for v in SESSION_ENV for x in ("-u", v)]
    env += [f"CLAUDE_CONFIG_DIR={origin.config}"] if origin.config else ["-u", "CLAUDE_CONFIG_DIR"]
    default = "" if origin.config else (
        'if [ -f "$HOME/.claude/.claude.json" ]; then export CLAUDE_CONFIG_DIR="$HOME/.claude"; fi; ')
    cmd = shlex.join(["env", *env, "bash", "-lc", f"{default}exec {claude}"])
    tmux = shlex.join(["tmux", "new-session", "-d", "-s", name, "-c", origin.cwd, cmd])
    if origin.config:
        cfg, login = shlex.quote(origin.config), shlex.quote(origin.config + "/.claude.json")
        shown = origin.config
    else:
        cfg, shown = '"$HOME/.claude"', "~/.claude"
        login = ('"$([ -f "$HOME/.claude/.claude.json" ] && echo "$HOME/.claude/.claude.json" '
                 '|| echo "$HOME/.claude.json")"')
    transcript = f'{cfg}/projects/*/{shlex.quote(origin.session + ".jsonl")}'
    return (f"where={shlex.quote(shown)}; f=$(ls {transcript} 2>/dev/null | head -n1); "
            f"""owner=$([ -n "$f" ] && grep -F '"bridgeSessionId":"{cse}"' "$f" | """
            """grep -o '"ownerAccountUuid":"[^"]*"' | head -n1 | cut -d'"' -f4); """
            f"acct=$(python3 -c {shlex.quote(_ACCOUNT_PY)} {login} 2>/dev/null); "
            'if [ -n "$owner" ] && [ "$owner" != "$acct" ]; then '
            'echo "$where is logged in as account ${acct:-unknown}, not $owner that owns '
            'this session: resumed there, it would belong to that account" >&2; '
            f'exit {WRONG_ACCOUNT}; fi; {tmux}')


def why(err: Exception) -> str:
    """What went wrong, for a person: a failed command's stderr, never the command itself
    (str(err) quotes all of it, the script sent to the host included)."""
    if isinstance(err, subprocess.CalledProcessError):
        return (err.stderr or "").strip() or f"exit {err.returncode}"
    if isinstance(err, subprocess.TimeoutExpired):
        return f"timed out after {err.timeout:g} s"
    return str(err) or type(err).__name__


def _run(argv: list[str]) -> str:
    return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          check=True, timeout=120).stdout


class Fleet:
    """The census as the app sees it: panes to type into, and where each session ran.
    Origins seen in a census are kept in *state*, so a session stopped since is found
    without a search."""

    def __init__(self, cards: Callable[[], list[dict[str, Any]]] = _tmux.cards,
                 state: Path = STATE, run: Run = _run, here: str | None = None) -> None:
        self.cards, self.state, self.run = cards, state, run
        self.here = here or socket.gethostname()
        self.last_cards: list[dict[str, Any]] = []  # the cards of the last census that ran
        self.hosts: set[str] = set()
        self.unattached: dict[str, _unattached.Unattached] = {}  # live, not on Remote Control
        self.origins: dict[str, Origin] = self._load()

    def _load(self) -> dict[str, Origin]:
        try:
            raw = json.loads(self.state.read_text())
            return {k: Origin(**v) for k, v in raw.items()}
        except (OSError, ValueError, TypeError):
            return {}

    def _save(self) -> None:
        try:
            self.state.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state.with_suffix(".tmp")
            tmp.write_text(json.dumps({k: asdict(v) for k, v in self.origins.items()}, indent=1))
            tmp.replace(self.state)
        except OSError:
            pass  # only a cache: the next start searches the hosts

    @property
    def _cards_file(self) -> Path:
        return self.state.with_name("census.json")

    def remembered_cards(self) -> list[dict[str, Any]]:
        """The cards of the last census of an earlier start: a census takes about 30 s, and the
        list shows them until it is done. [] without one."""
        try:
            cards = json.loads(self._cards_file.read_text())
        except (OSError, ValueError):
            return []
        return [c for c in cards if isinstance(c, dict)] if isinstance(cards, list) else []

    def _remember_cards(self) -> None:
        try:
            self._cards_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._cards_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.last_cards))
            tmp.replace(self._cards_file)
        except OSError:
            pass  # only a cache: the next start waits for its census

    def census(self) -> dict[str, _tmux.Pane]:
        """Run the census: remember hosts and origins, return the panes (`_tmux.census`)."""
        cards = self.cards()
        self.last_cards = cards
        self._remember_cards()
        self.hosts = {h for c in cards if (h := (c.get("x-fleet") or {}).get("host"))}
        self.unattached = _unattached.from_cards(cards)
        found = origins_from_cards(cards)
        if any(self.origins.get(k) != v for k, v in found.items()):
            self.origins.update(found)
            self._save()
        return _tmux.panes_from_cards(cards)

    def locate(self, cse: str) -> Origin | None:
        """Where *cse* last ran: remembered, else searched for on every host, in parallel
        (a host that does not answer is skipped)."""
        if cse in self.origins:
            return self.origins[cse]
        if not self.hosts:
            self.census()
        script = find_script(cse)

        def search(host: str) -> Origin | None:
            try:
                return parse_found(host, self.run(on_host(host, script, self.here)))
            except (OSError, subprocess.SubprocessError):
                return None

        hosts: Iterable[str] = sorted(self.hosts | {self.here})
        with ThreadPoolExecutor(max_workers=8) as pool:
            origin = next((o for o in pool.map(search, hosts) if o), None)
        if origin:
            self.origins[cse] = origin
            self._save()
        return origin

    def start(self, cse: str, origin: Origin, title: str, now: datetime | None = None) -> str:
        """Start *cse* again; returns the tmux session name. Raises OSError / SubprocessError
        (exit WRONG_ACCOUNT: the host's login does not own it)."""
        name = tmux_name(title, now or datetime.now())
        self.run(on_host(origin.host, start_script(cse, origin, title, name), self.here))
        return name
