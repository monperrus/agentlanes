"""End the Claude Code process of a session on the host that runs it.

Archiving only cuts the Remote Control link: the process goes on working, and spending
tokens, with nobody seeing it. So `x` ends the process first. The script (TERMINATE, run
with python3 on the host, over ssh unless it is this one) finds it by Claude Code's own
`~/.claude*/sessions/<pid>.json`, sends SIGTERM (Claude Code then saves, ends its shells
and exits) and, if it is still there after GRACE seconds, SIGKILL.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor

from . import _restart

GRACE = 15.0  # seconds between SIGTERM and SIGKILL; an exit takes about 4

# Run on the host: python3 -c TERMINATE <cse_id> <local session id> <grace>.
# A process belongs to the session when its file names it, or names no Remote Control
# session (its link is down) but runs the same conversation.
TERMINATE = r'''
import glob, json, os, signal, sys, time
cse, local, grace = sys.argv[1], sys.argv[2], float(sys.argv[3])
bridge = "session_" + cse[len("cse_"):]

def alive(pid, start):
    try:
        stat = open("/proc/%d/stat" % pid).read().rsplit(")", 1)[1].split()
    except OSError:
        return False
    return stat[0] not in "ZX" and stat[19] == str(start)

def gone(procs, seconds):
    end = time.time() + seconds
    while any(alive(*p) for p in procs):
        if time.time() > end:
            return False
        time.sleep(0.1)
    return True

procs = []
for path in glob.glob(os.path.expanduser("~") + "/.claude*/sessions/*.json"):
    try:
        d = json.load(open(path))
    except (OSError, ValueError):
        continue
    its = d.get("bridgeSessionId")
    if its != bridge and (its or not local or d.get("sessionId") != local):
        continue
    # without procStart the pid may be another process's by now: never signal it
    if isinstance(d.get("pid"), int) and d.get("procStart") and alive(d["pid"], d["procStart"]):
        procs.append((d["pid"], d["procStart"]))
for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5)):
    for pid, start in procs:
        if alive(pid, start):
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
    if gone(procs, wait):
        break
print(json.dumps({"ended": [p[0] for p in procs if not alive(*p)],
                  "left": [p[0] for p in procs if alive(*p)]}))
'''


class NotTerminated(Exception):
    """The session's process may still run; the message says why."""


def _why(err: Exception) -> str:
    if isinstance(err, subprocess.CalledProcessError):
        return ((err.stderr or "").strip().splitlines() or [f"exit {err.returncode}"])[-1]
    return str(err)


def _on(fleet: _restart.Fleet, host: str, cse: str, local: str, grace: float) -> list[int]:
    """Run the script on *host*; returns the pids it ended."""
    script = shlex.join(["python3", "-c", TERMINATE, cse, local, str(grace)])
    try:
        said = json.loads(fleet.run(_restart.on_host(host, script, fleet.here)))
        ended, left = list(said["ended"]), list(said["left"])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as err:
        raise NotTerminated(f"{host}: {_why(err)}") from err
    if left:
        raise NotTerminated(f"pid {left[0]} on {host} survived SIGKILL")
    return ended


def terminate(fleet: _restart.Fleet, cse: str, connected: bool, grace: float = GRACE) -> str:
    """End the process running *cse*; returns what was done, for the user. Raises
    NotTerminated when its host does not answer, or when claude.ai says a process is
    *connected* and none was found.

    A session with no transcript (nothing typed in it yet) has no known host: every host is
    asked for the process. The hosts that did not answer are named in what is returned."""
    try:
        origin = fleet.locate(cse)
    except (OSError, subprocess.SubprocessError, ValueError) as err:
        raise NotTerminated(_why(err)) from err
    hosts = [origin.host] if origin else sorted(fleet.hosts | {fleet.here})

    def end(host: str) -> list[int] | NotTerminated:
        try:
            return _on(fleet, host, cse, origin.session if origin else "", grace)
        except NotTerminated as err:
            return err

    with ThreadPoolExecutor(max_workers=8) as pool:
        said = dict(zip(hosts, pool.map(end, hosts), strict=True))
    failed = [e for e in said.values() if isinstance(e, NotTerminated)]
    ended = [f"ended pid {pid} on {h}" for h, pids in said.items()
             if not isinstance(pids, NotTerminated) for pid in pids]
    if ended:
        return ", ".join(ended)
    if failed and (origin or connected):
        raise NotTerminated("; ".join(map(str, failed)))
    if connected:
        raise NotTerminated(f"it is connected, but no process runs it on {', '.join(hosts)} "
                            "(just ended? try again in a minute)")
    return f"no process ran it on {', '.join(hosts)}" + "".join(
        f"; no answer from {e}" for e in failed)
