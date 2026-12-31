"""The claude.ai accounts Claude Code is logged in as across the fleet, with credentials.

An account sees only its own Remote Control sessions, so `Agents` lists each one's. A Claude
Code config dir (`~/.claude`, or any `~/.claude*` used as CLAUDE_CONFIG_DIR) holds one
login: `.credentials.json` (OAuth and trusted-device tokens) and, for its account,
`.claude.json` `oauthAccount`. For `~/.claude`, that file is in it when Claude Code runs with
CLAUDE_CONFIG_DIR set to it, and is `~/.claude.json` when it runs without: the first is
preferred, as the second may be blocked or stale. An account logged in on
this host is read from its file; one logged in only on another host is read from there
over ssh, on demand. Tokens are never refreshed here: that rotates the refresh token and
logs that Claude Code out. A host whose Claude Code does not run lets its token expire.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ccremote import Credentials, CredentialsSource, from_file

from ._hosts import Run, on_host

# Prints a JSON list: one {dir, account, email, org, usable} per config dir holding a login; usable:
# it has a token (a logout may leave the file, with an empty one). The arguments are more names to
# try in ~, with ~/.claude and $CLAUDE_CONFIG_DIR: a sandbox may allow these dirs but not listing ~.
_SCAN_PY = """
import glob, json, os, sys
home = os.path.expanduser("~")
out = []
dirs = {d.rstrip("/") for d in glob.glob(home + "/.claude*/")}
dirs.update(home + "/" + name for name in [".claude", *sys.argv[1:]])
if os.environ.get("CLAUDE_CONFIG_DIR"):
    dirs.add(os.environ["CLAUDE_CONFIG_DIR"].rstrip("/"))
for d in sorted(dirs, key=lambda d: (d != home + "/.claude", d)):  # the default dir first
    try:
        oauth = json.load(open(d + "/.credentials.json")).get("claudeAiOauth") or {}
        usable = bool(oauth.get("accessToken"))
    except (OSError, ValueError, AttributeError):
        continue
    a = {}
    for cfg in [d + "/.claude.json"] + ([home + "/.claude.json"] if d == home + "/.claude" else []):
        try:
            a = json.load(open(cfg)).get("oauthAccount") or {}
        except (OSError, ValueError, AttributeError):
            continue
        if a.get("accountUuid"):
            break
    if a.get("accountUuid"):
        out.append({"dir": d, "account": a["accountUuid"], "email": a.get("emailAddress") or "",
                    "org": a.get("organizationUuid") or "", "usable": usable})
print(json.dumps(out))
"""
EARLY = 300  # seconds before expiresAt that a remote token is read again
STALE = 60  # seconds an already expired remote token is kept: its host is not refreshing it


@dataclass(frozen=True)
class Account:
    uuid: str
    label: str  # short, for the session list: the email's local part, no +tag
    host: str
    dir: str  # the config dir on *host*
    creds: CredentialsSource = field(compare=False, repr=False)

    @property
    def where(self) -> str:
        return f"{self.host}:{self.dir}"


def label_of(email: str, uuid: str) -> str:
    """`robert2` for robert2+claude@…; the uuid's first 8 characters without an email."""
    return email.split("@")[0].split("+")[0] or uuid[:8]


class RemoteCredentials:
    """A credentials file on another host, read over ssh when the copy in memory nears
    its `expiresAt`. Thread-safe: clients call it from worker threads."""

    def __init__(self, host: str, path: str, run: Run, here: str,
                 clock: Callable[[], float] = time.time) -> None:
        self.host, self.path, self.run, self.here, self.clock = host, path, run, here, clock
        self.lock = threading.Lock()
        self.cached: Credentials | None = None
        self.until = 0.0

    def __call__(self) -> Credentials:
        with self.lock:
            now = self.clock()
            if self.cached is None or now >= self.until:
                data = json.loads(self.run(on_host(self.host, f"cat {shlex.quote(self.path)}",
                                                   self.here)))
                oauth = data["claudeAiOauth"]
                if not oauth["accessToken"]:
                    raise LookupError(f"logged out on {self.host}")
                self.cached = Credentials(oauth["accessToken"], data.get("trustedDeviceToken"))
                expires = float(oauth.get("expiresAt") or 0) / 1000
                self.until = expires - EARLY if expires - EARLY > now else now + STALE
            return self.cached


def scan(host: str, run: Run, here: str, names: Iterable[str] = ()) -> list[dict[str, Any]] | None:
    """The logins in *host*'s config dirs, *names* tried even when its ~ cannot be listed; None
    when it does not answer."""
    script = shlex.join(["python3", "-c", _SCAN_PY, *names])
    try:
        out = json.loads(run(on_host(host, script, here)) or "[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if not isinstance(out, list):
        return None
    return [d for d in out if isinstance(d, dict) and d.get("account") and d.get("dir")]


def discover(hosts: Iterable[str], run: Run, here: str,
             known: Iterable[Account] = ()) -> list[Account]:
    """One Account per account uuid: this host's first dir holding it (read from its file),
    else the first other host's (read over ssh). This host's accounts come first. A login
    without a token is none.

    A *known* account not found again is kept when its host did not answer or was not
    asked (a census that missed it): only a host that answers without it drops it."""
    others = sorted(set(hosts) - {here})
    with ThreadPoolExecutor(max_workers=8) as pool:
        found = list(pool.map(lambda h: (h, scan(h, run, here)), others))
    names = sorted({Path(d["dir"]).name for _, logins in found for d in logins or []})
    found.insert(0, (here, scan(here, run, here, names)))
    answered = {host for host, logins in found if logins is not None}
    accounts: dict[str, Account] = {}
    for host, logins in found:
        for d in logins or []:
            if d["account"] in accounts or not d.get("usable"):
                continue
            path = d["dir"] + "/.credentials.json"
            creds: CredentialsSource = (from_file(Path(path)) if host == here
                                        else RemoteCredentials(host, path, run, here))
            accounts[d["account"]] = Account(d["account"], label_of(d["email"], d["account"]),
                                             host, d["dir"], creds)
    for a in known:
        if a.uuid and a.uuid not in accounts and a.host not in answered:
            accounts[a.uuid] = a
    return list(accounts.values())
