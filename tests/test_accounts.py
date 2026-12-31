"""Account discovery runs its real scan script against fake homes, one per host."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from ccremote import Credentials

from agentlanes._accounts import EARLY, STALE, RemoteCredentials, discover, label_of


def login(home: Path, folder: str, account: str, email: str = "", token: str = "tok",
          expires_ms: int = 0) -> None:
    """A config dir *folder* logged in as *account* (`.claude` keeps it in ~/.claude.json)."""
    d = home / folder
    d.mkdir(parents=True, exist_ok=True)
    (d / ".credentials.json").write_text(json.dumps(
        {"claudeAiOauth": {"accessToken": token, "expiresAt": expires_ms},
         "trustedDeviceToken": f"td-{token}"}))
    cfg = home / ".claude.json" if folder == ".claude" else d / ".claude.json"
    cfg.write_text(json.dumps({"oauthAccount": {"accountUuid": account, "emailAddress": email,
                                                "organizationUuid": "org"}}))


def fleet_run(homes: dict[str, Path], calls: list[str] | None = None):  # type: ignore[no-untyped-def]
    """Run what would go over ssh to host H locally with HOME=homes[H]; a host without a
    home does not answer."""
    def run(argv: list[str]) -> str:
        host, script = ("here", argv[2]) if argv[0] == "sh" else (argv[-2], argv[-1])
        if calls is not None:
            calls.append(host)
        if host not in homes:
            raise subprocess.CalledProcessError(255, argv)
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CONFIG_DIR"}
        return subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=True,
                              env={**env, "HOME": str(homes[host])}).stdout
    return run


def test_one_account_per_uuid_this_host_first_default_dir_first(tmp_path: Path) -> None:
    here, cedar, wil = tmp_path / "here", tmp_path / "cedar", tmp_path / "willow"
    login(here, ".claude-work", "A", "alice@example.com", token="work")
    login(here, ".claude", "A", "alice@example.com", token="default")
    login(here, ".claude-robert2", "B", "robert@example.org")
    login(cedar, ".claude", "A")
    login(wil, ".claude", "C", "hazelbranch@example.org", token="wil")
    login(wil, ".claude-x", "B")
    run = fleet_run({"here": here, "cedar": cedar, "willow": wil})
    accounts = discover(["willow", "cedar", "down"], run, "here")
    assert [(a.uuid, a.label, a.host, Path(a.dir).name) for a in accounts] == [
        ("A", "alice", "here", ".claude"),
        ("B", "robert", "here", ".claude-robert2"),
        ("C", "hazelbranch", "willow", ".claude")]
    assert accounts[0].creds() == Credentials("default", "td-default")
    assert isinstance(accounts[2].creds, RemoteCredentials)
    assert accounts[2].creds() == Credentials("wil", "td-wil")


def test_a_known_account_is_kept_while_its_host_is_silent_dropped_once_it_answers(
        tmp_path: Path) -> None:
    here, wil = tmp_path / "here", tmp_path / "willow"
    login(here, ".claude", "A", "alice@example.com")
    login(wil, ".claude", "C", "hazelbranch@example.org")
    homes = {"here": here, "willow": wil}
    known = discover(["willow"], fleet_run(homes), "here")
    assert [a.uuid for a in known] == ["A", "C"]
    del homes["willow"]  # ssh fails
    assert discover(["willow"], fleet_run(homes), "here", known) == known
    assert discover([], fleet_run(homes), "here", known) == known, "census missed the host"
    homes["willow"] = wil
    (wil / ".claude" / ".credentials.json").unlink()  # logged out: it answers without C
    assert [a.uuid for a in discover(["willow"], fleet_run(homes), "here", known)] == ["A"]


def test_a_dir_without_login_or_without_account_is_skipped(tmp_path: Path) -> None:
    here = tmp_path / "here"
    (here / ".claude-empty").mkdir(parents=True)
    login(here, ".claude-noaccount", "X")
    (here / ".claude-noaccount" / ".claude.json").write_text("{}")
    (here / ".claude.json").write_text("not json")
    assert discover([], fleet_run({"here": here}), "here") == []


def test_an_empty_token_is_no_login(tmp_path: Path) -> None:
    here, cedar = tmp_path / "here", tmp_path / "cedar"
    login(here, ".claude", "A", token="")  # logged out here: the other host's login serves
    login(cedar, ".claude", "A")
    login(cedar, ".claude-b", "B", token="")
    homes = {"here": here, "cedar": cedar}
    assert [(a.uuid, a.host) for a in discover(["cedar"], fleet_run(homes), "here")] == [
        ("A", "cedar")]


def test_a_home_that_cannot_be_listed_still_gives_its_own_logins(tmp_path: Path) -> None:
    """A sandbox may allow the config dirs and not `ls ~`: the names seen on the other hosts are
    tried, a login that is only a leftover there included."""
    here, cedar = tmp_path / "here", tmp_path / "cedar"
    login(here, ".claude", "A", token="mine")
    login(here, ".claude-b", "B", token="mine")
    login(cedar, ".claude", "A")
    login(cedar, ".claude-b", "B", token="")
    here.chmod(0o311)
    try:
        found = discover(["cedar"], fleet_run({"here": here, "cedar": cedar}), "here")
        assert [(a.uuid, a.host, a.creds().access_token) for a in found] == [
            ("A", "here", "mine"), ("B", "here", "mine")]
    finally:
        here.chmod(0o755)


def test_remote_credentials_without_a_token_say_so() -> None:
    creds = RemoteCredentials("cedar", "/x/.credentials.json", lambda argv: json.dumps(
        {"claudeAiOauth": {"accessToken": "", "expiresAt": 0}}), "here")
    with pytest.raises(LookupError, match="logged out on cedar"):
        creds()


def test_the_default_dir_is_found_when_its_account_is_inside_it(tmp_path: Path) -> None:
    here = tmp_path / "here"
    login(here, ".claude", "STALE")
    inside = {"oauthAccount": {"accountUuid": "A", "emailAddress": "alice@example.com"}}
    (here / ".claude" / ".claude.json").write_text(json.dumps(inside))
    assert [a.uuid for a in discover([], fleet_run({"here": here}), "here")] == ["A"]
    (here / ".claude.json").write_text("DO NOT USE THIS FILE")  # blocked, as on ash
    assert [a.uuid for a in discover([], fleet_run({"here": here}), "here")] == ["A"]


def test_label_falls_back_to_the_uuid() -> None:
    assert label_of("", "456d1fb7-1bfe") == "456d1fb7"
    assert label_of("hazelbranch@x.org", "u") == "hazelbranch"
    assert label_of("robert2+claude@x.org", "u") == "robert2"


def test_remote_credentials_are_read_again_only_near_expiry(tmp_path: Path) -> None:
    home = tmp_path / "willow"
    now = [1_000_000.0]
    login(home, ".claude", "C", token="t1", expires_ms=int((now[0] + 3600) * 1000))
    calls: list[str] = []
    creds = RemoteCredentials("willow", str(home / ".claude" / ".credentials.json"),
                              fleet_run({"willow": home}, calls), "here", clock=lambda: now[0])
    assert creds().access_token == "t1"
    login(home, ".claude", "C", token="t2", expires_ms=int((now[0] + 7200) * 1000))
    now[0] += 3600 - EARLY - 1
    assert creds().access_token == "t1" and len(calls) == 1
    now[0] += 2
    assert creds().access_token == "t2" and len(calls) == 2


def test_an_expired_remote_token_is_kept_a_minute_not_read_on_every_call(tmp_path: Path) -> None:
    home = tmp_path / "willow"
    now = [1_000_000.0]
    login(home, ".claude", "C", token="old", expires_ms=int((now[0] - 10) * 1000))
    calls: list[str] = []
    creds = RemoteCredentials("willow", str(home / ".claude" / ".credentials.json"),
                              fleet_run({"willow": home}, calls), "here", clock=lambda: now[0])
    creds()
    now[0] += STALE - 1
    creds()
    assert len(calls) == 1
    now[0] += 2
    creds()
    assert len(calls) == 2
