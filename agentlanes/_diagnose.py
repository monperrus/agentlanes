"""Why a session is not connected to claude.ai: asked of the host it ran on.

`connection_status` only says that no Remote Control link is up. The host tells the rest:
Claude Code writes `~/.claude*/sessions/<pid>.json` (`bridgeSessionId: session_<id>`,
`procStart`, `tmux`, `status`) while a process runs and removes it on a clean exit, so
a file whose process is gone marks a kill or a crash. The probe (PROBE, run with python3
on the host, over ssh unless it is this one) prints facts as JSON; `verdict` reads them.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import _hosts, _restart

# Claude Code's words when its login no longer works (pane or API error): needs /login
LOGIN = re.compile(r"/login|auth login|OAuth token|full-scope login|authentication_error|"
                   r"Invalid API key|not logged in",
                   re.IGNORECASE)
SSH_FAILED = 255  # ssh's exit status when it could not reach the host

# Run on the host: python3 -c PROBE <cse_id> <local session id> <config dir>.
PROBE = r'''
import glob, json, os, subprocess, sys, time, urllib.error, urllib.request
cse, local, config = sys.argv[1:4]
bridge = "session_" + cse[len("cse_"):]
home = os.path.expanduser("~")
out = {"now": time.time(), "boot": None, "procs": [], "transcript": None, "net": None,
       "login": None}
try:
    out["boot"] = next(int(l.split()[1]) for l in open("/proc/stat") if l.startswith("btime"))
except (OSError, StopIteration):
    pass

def alive(pid, start):
    try:
        stat = open("/proc/%d/stat" % pid).read()
    except OSError:
        return False
    return not start or stat.rsplit(")", 1)[1].split()[19] == str(start)

def tmux(*args):
    try:
        r = subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None

for path in sorted(glob.glob(home + "/.claude*/sessions/*.json")):
    try:
        d = json.load(open(path))
    except (OSError, ValueError):
        continue
    if d.get("bridgeSessionId") != bridge and not (local and d.get("sessionId") == local):
        continue
    p = {k: d.get(k) for k in ("pid", "status", "tmux", "updatedAt", "version", "name",
                               "bridgeSessionId", "sessionId")}
    p["file"] = path
    p["alive"] = isinstance(d.get("pid"), int) and alive(d["pid"], d.get("procStart"))
    if p["alive"]:  # the name only: a setup-token token in its environment wins over a login
        try:
            env = open("/proc/%d/environ" % d["pid"], "rb").read().split(b"\0")
            p["env_token"] = any(v.startswith(b"CLAUDE_CODE_OAUTH_TOKEN=") and len(v) > 24
                                 for v in env)
        except OSError:
            pass
    pane = (d.get("tmux") or "").rpartition(".")[2]
    if pane.startswith("%"):
        state = tmux("display-message", "-p", "-t", pane, "#{pane_dead} #{pane_current_command}")
        if state:
            dead, _, cmd = state.strip().partition(" ")
            screen = tmux("capture-pane", "-p", "-t", pane, "-S", "-15") or ""
            lines = [l.rstrip() for l in screen.splitlines()]
            while lines and not lines[-1]:
                lines.pop()
            p["pane"] = {"id": pane, "dead": dead == "1", "command": cmd, "tail": lines[-8:]}
    out["procs"].append(p)

creds = (config or home + "/.claude") + "/.credentials.json"
try:  # whether the config dir holds a full login now (token lengths only, never values)
    o = json.load(open(creds)).get("claudeAiOauth") or {}
    out["login"] = {"ok": bool(o.get("accessToken") and o.get("refreshToken")),
                    "written": os.path.getmtime(creds)}
except (OSError, ValueError, AttributeError):
    pass

if local:
    cfg = config or home + "/.claude"
    files = glob.glob(cfg + "/projects/*/" + glob.escape(local) + ".jsonl")
    if files:
        f = files[0]
        t = {"file": f, "mtime": os.path.getmtime(f), "last": None, "error": None}
        with open(f, "rb") as fh:
            fh.seek(max(0, os.path.getsize(f) - 262144))
            tail = fh.read().decode("utf-8", "replace").splitlines()
        for line in reversed(tail):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict):
                continue
            if t["last"] is None and e.get("timestamp"):
                t["last"] = {"type": e.get("type"), "timestamp": e["timestamp"]}
            if t["error"] is None and (e.get("isApiErrorMessage") or e.get("level") == "error"):
                c = (e.get("message") or {}).get("content") or e.get("content") or ""
                if isinstance(c, list):
                    c = " ".join(x.get("text", "") for x in c if isinstance(x, dict))
                t["error"] = {"text": str(c)[:300], "timestamp": e.get("timestamp")}
            if t["last"] and t["error"]:
                break
        out["transcript"] = t

if any(p["alive"] for p in out["procs"]):
    try:
        urllib.request.urlopen(os.environ.get("PROBE_URL", "https://api.anthropic.com/"),
                               timeout=8)
        out["net"] = "ok"
    except urllib.error.HTTPError:
        out["net"] = "ok"  # it answered
    except Exception as err:
        out["net"] = str(getattr(err, "reason", err))[:200]
print(json.dumps(out))
'''


def probe_argv(cse: str, origin: _restart.Origin, here: str) -> list[str]:
    _restart._check_cse(cse)
    script = shlex.join(["python3", "-c", PROBE, cse, origin.session, origin.config])
    return _hosts.on_host(origin.host, script, here)


@dataclass
class Diagnosis:
    """What the host said about a disconnected session; `alive`: a Claude Code process runs
    its conversation there (do not start a second one); `gone`: the host answered, and no
    process can bring this session back (none runs, or it is on another session now)."""
    headline: str
    details: list[str] = field(default_factory=list)
    alive: bool = False
    gone: bool = False
    at: datetime = field(default_factory=datetime.now)

    @property
    def icon(self) -> str:
        """The headline's leading emoji: 🔑 🟡 💀 🔄 ⏹ 🔌 ❔."""
        return self.headline.split(" ", 1)[0]

    def text(self) -> str:
        return "\n".join([self.headline, *self.details])


def _when(ts: float | None) -> str:
    return f"{datetime.fromtimestamp(ts):%Y-%m-%d %H:%M}" if ts else "?"


def _iso(ts: str | None) -> float | None:
    try:
        return datetime.fromisoformat(str(ts)).timestamp()
    except ValueError:
        return None


def said_in_pane(tail: list[str]) -> str:
    """Claude Code's own reason, as its pane shows it: `Remote Control disconnected — OAuth
    token unavailable — run /login to restore Remote Control`, wrapped in a box; "" if none."""
    above = []  # the lines above the prompt box, whose border starts with ─
    for line in tail:
        if line.lstrip().startswith("─"):
            break
        above.append(line)
    flat = " ".join(re.sub(r"[│╭╮╰╯─]", " ", line).strip() for line in above)
    m = re.search(r"Remote Control (?:disconnected|failed|error|requires)\b[^✔⏵❯]*", " ".join(flat.split()))
    return m.group(0).strip() if m else ""


def verdict(host: str, facts: dict[str, Any], cse: str = "") -> Diagnosis:
    """The diagnosis of *cse* the probe's *facts* support, most specific first."""
    procs: list[dict[str, Any]] = facts.get("procs") or []
    t: dict[str, Any] | None = facts.get("transcript")
    boot = facts.get("boot")
    details: list[str] = []
    for p in procs:
        pane = p.get("pane")
        if pane:
            what = "dead" if pane["dead"] else f"runs {pane['command']}"
            details.append(f"tmux pane {pane['id']} ({p.get('tmux')}) {what}; its last lines:")
            details += [f"  │ {line}" for line in pane["tail"]]
    if t:
        last = t.get("last") or {}
        details.append(f"transcript {t['file']}: last entry {last.get('type', '?')} at "
                       f"{_when(_iso(last.get('timestamp')) or t.get('mtime'))}")
        if t.get("error"):
            err = t["error"]
            details.append(f"last error ({_when(_iso(err.get('timestamp')))}): {err['text']}")
    else:
        details.append("no transcript of it on this host")

    live = [p for p in procs if p.get("alive")]
    if live:
        p = live[0]
        net = facts.get("net")
        said = said_in_pane((p.get("pane") or {}).get("tail") or [])
        login = facts.get("login") or {}
        if LOGIN.search(said) and p.get("env_token"):
            what = "🔑 setup-token only, alive"
            said += (" — it runs with CLAUDE_CODE_OAUTH_TOKEN, which Remote Control refuses: "
                     "restart it without that variable")
        elif LOGIN.search(said) and login.get("ok"):
            what = "🟡 alive but disconnected"
            said += (f" — but {host} is logged in again (since {_when(login.get('written'))}): "
                     "type /remote-control in its pane")
        elif LOGIN.search(said):
            what = "🔑 login required, alive"
        else:
            what = "🟡 alive but disconnected"
        cause = f"its pane says: {said}" if said else (
            "the host does not reach api.anthropic.com (" + str(net) + "): a network problem"
            if net != "ok" else
            "the host reaches api.anthropic.com, so the Remote Control link itself "
            "dropped, or Remote Control was turned off in that session")
        head = (f"{what}: Claude Code {p.get('version') or ''} runs it on "
                f"{host} (pid {p['pid']}, {p.get('status') or '?'}, last active "
                f"{_when((p.get('updatedAt') or 0) / 1000)}); {cause}. Do not start it again: "
                "that would be a second Claude Code on the same conversation. Reconnect it in "
                "its pane" + ("." if said else " (/remote-control)."))
        # `--resume` may attach the conversation to a new session: this one is then left behind
        own = {None, "", "session_" + cse.removeprefix("cse_")}
        moved = bool(cse) and all(p.get("bridgeSessionId") not in own for p in live)
        return Diagnosis(head, details, alive=True, gone=moved)
    activity = max([(p.get("updatedAt") or 0) / 1000 for p in procs]
                   + [(t or {}).get("mtime") or 0])
    rebooted = bool(boot and activity and boot > activity)
    err, last = (t or {}).get("error") or {}, (t or {}).get("last") or {}
    login = facts.get("login") or {}
    relogged = login.get("ok") and (login.get("written") or 0) > (_iso(err.get("timestamp")) or 0)
    if err and err.get("timestamp") == last.get("timestamp") and LOGIN.search(err["text"]) \
            and not relogged:
        head = (f"🔑 login required: no Claude Code process on {host} runs it, and its last "
                f"words were a login error; log in there, then start it again.")
    elif procs:
        p = procs[0]
        head = (f"💀 its Claude Code process (pid {p['pid']}) on {host} is gone without a clean "
                f"exit, last active {_when(activity)}: ")
        head += (f"the host rebooted at {_when(boot)}." if rebooted
                 else "killed or crashed (see the pane and the last error below).")
    elif not t:
        head = (f"❔ no trace of it on {host}: no Claude Code process runs it, and its "
                "transcript is gone.")
    elif rebooted:
        head = (f"🔄 {host} rebooted at {_when(boot)}, after its last activity "
                f"({_when(activity)}): no Claude Code process runs it now.")
    else:
        head = (f"⏹ exited: no Claude Code process on {host} runs it; it ended cleanly "
                f"(no session file left), last active {_when(activity or None)}.")
    return Diagnosis(head, details, gone=True)


def diagnose(fleet: _restart.Fleet, cse: str) -> Diagnosis:
    """Find where *cse* ran and ask that host; never raises."""
    try:
        origin = fleet.locate(cse)
    except (OSError, ValueError, subprocess.SubprocessError) as err:
        return Diagnosis(f"❔ could not look for where it ran: {err}")
    if origin is None:
        hosts = ", ".join(sorted(fleet.hosts | {fleet.here}))
        return Diagnosis(f"❔ no transcript bound to it on {hosts}: it ran on a host the "
                         "census does not know, or its transcript is gone.")
    try:
        out = fleet.run(probe_argv(cse, origin, fleet.here))
    except subprocess.CalledProcessError as err:
        why = (err.stderr or "").strip().splitlines()[-1:] or [f"exit {err.returncode}"]
        if err.returncode == SSH_FAILED:
            return Diagnosis(f"🔌 {origin.host} does not answer ({why[0]}): asleep, off or "
                             "offline. A Claude Code process there may be alive and reconnect "
                             "by itself once the host is back.")
        return Diagnosis(f"❔ the probe failed on {origin.host}: {why[0]}")
    except subprocess.TimeoutExpired:
        return Diagnosis(f"🔌 {origin.host} did not answer in time: asleep, overloaded or "
                         "offline. A Claude Code process there may still be alive.")
    except OSError as err:
        return Diagnosis(f"❔ could not reach {origin.host}: {err}")
    try:
        facts = json.loads(out)
    except ValueError:
        return Diagnosis(f"❔ the probe on {origin.host} said: {out.strip()[:200]}")
    return verdict(origin.host, facts, cse)
