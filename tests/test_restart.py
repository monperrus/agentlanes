from __future__ import annotations

import json
import os
import shlex
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from agentlanes._hosts import on_host
from agentlanes._restart import (
    WRONG_ACCOUNT,
    Fleet,
    Origin,
    config_of,
    find_script,
    origins_from_cards,
    parse_found,
    start_script,
    tmux_name,
)
from agentlanes._tmux import Pane

CSE = "cse_01Example00000000000000A"


def card(host: str, cse: str, cwd: str, session: str, transcript: str | None = None) -> dict[str, Any]:
    x: dict[str, Any] = {"host": host, "cwd": cwd, "session": session}
    if transcript:
        x["read"] = [{"means": "claude-transcript", "address": transcript, "host": host}]
    return {"supportedInterfaces": [
        {"url": f"tmux://{host}/main:0.0?pane=%251"},
        {"url": "claude-remote-control://session_" + cse.removeprefix("cse_")}],
        "x-fleet": x}


def test_origins_from_cards_take_the_transcript_file_as_the_local_id() -> None:
    cards = [card("cedar", CSE, "/home/m/r", "e511", "/home/m/.claude/projects/-r/f263.jsonl"),
             card("willow", "cse_b", "/home/m/s", "abcd"),
             {"supportedInterfaces": [{"url": "tmux://x/a?pane=%251"}], "x-fleet": {"host": "x"}}]
    assert origins_from_cards(cards) == {CSE: Origin("cedar", "/home/m/r", "f263"),
                                         "cse_b": Origin("willow", "/home/m/s", "abcd")}


def write_transcript(home: Path, folder: str, local: str, cse: str, cwds: list[str],
                     config: str = ".claude") -> None:
    d = home / config / "projects" / folder
    d.mkdir(parents=True, exist_ok=True)
    lines = [{"type": "user", "cwd": c, "sessionId": local} for c in cwds]
    lines.insert(1, {"type": "bridge-session", "sessionId": local, "bridgeSessionId": cse})
    (d / f"{local}.jsonl").write_text("".join(json.dumps(x, separators=(",", ":")) + "\n"
                                              for x in lines))


def run_find(home: Path, cse: str) -> str:
    return subprocess.run(on_host("here", find_script(cse), "here"), capture_output=True,
                          text=True, check=True, env={**os.environ, "HOME": str(home)}).stdout


def test_find_script_finds_the_transcript_and_its_first_cwd(tmp_path: Path) -> None:
    write_transcript(tmp_path, "-home-m-emo", "f11e", CSE, ["/home/m/emo", "/home/m/emo/data"])
    write_transcript(tmp_path, "-home-m-other", "aaaa", "cse_other", ["/home/m/other"])
    assert parse_found("willow", run_find(tmp_path, CSE)) == Origin("willow", "/home/m/emo",
                                                                      "f11e")


def test_find_script_prints_nothing_for_an_unknown_session(tmp_path: Path) -> None:
    write_transcript(tmp_path, "-home-m-other", "aaaa", "cse_other", ["/home/m/other"])
    assert run_find(tmp_path, CSE) == ""
    assert run_find(tmp_path / "no-such-home", CSE) == ""
    assert parse_found("h", "") is None


def test_find_script_does_not_match_a_session_id_prefix(tmp_path: Path) -> None:
    write_transcript(tmp_path, "-home-m-emo", "f11e", CSE + "X", ["/home/m/emo"])
    assert run_find(tmp_path, CSE) == ""


def test_find_script_refuses_what_is_not_a_session_id() -> None:
    with pytest.raises(ValueError):
        find_script("cse_x'; rm -rf ~; '")


ME, OTHER = "3038b0df", "456d1fb7"


def run_start(home: Path, origin: Origin, account: str | None, owner: str | None,
              config: str = ".claude") -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run start_script for real: *home*'s config dir *config* logged in as *account* (None:
    no .claude.json), the transcript in it owned by *owner* (None: no transcript); `tmux`
    records its argv."""
    if account is not None:
        login = home / ".claude.json" if config == ".claude" else home / config / ".claude.json"
        login.parent.mkdir(parents=True, exist_ok=True)
        login.write_text(json.dumps({"oauthAccount": {"accountUuid": account}}))
    if owner is not None:
        write_transcript(home, "-home-m-emo", origin.session, CSE, ["/home/m/emo"], config)
        f = home / config / "projects" / "-home-m-emo" / f"{origin.session}.jsonl"
        f.write_text(f.read_text().replace('"bridgeSessionId"',
                                           f'"ownerAccountUuid":"{owner}","bridgeSessionId"')
                     + json.dumps({"type": "bridge-session", "ownerAccountUuid": OTHER,
                                   "bridgeSessionId": "cse_later"}, separators=(",", ":")) + "\n")
    bin_ = home / "bin"
    bin_.mkdir(exist_ok=True)
    log = home / "tmux.argv"
    (bin_ / "tmux").write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {log}\n')
    (bin_ / "tmux").chmod(0o755)
    env = {**os.environ, "HOME": str(home), "PATH": f"{bin_}:{os.environ['PATH']}"}
    env.pop("CLAUDE_CONFIG_DIR", None)
    r = subprocess.run(on_host("here", start_script(CSE, origin, "emotions", "emotions-1432"), "here"),
                       check=False, capture_output=True, text=True, env=env)
    return r, (log.read_text().splitlines() if log.exists() else [])


def test_start_script_resumes_in_tmux_with_a_login_shell_and_no_inherited_identity(
        tmp_path: Path) -> None:
    r, argv = run_start(tmp_path, Origin("willow", "/home/m/emo dir", "f11e"), ME, ME)
    assert r.returncode == 0, r.stderr
    assert argv[:6] == ["new-session", "-d", "-s", "emotions-1432", "-c", "/home/m/emo dir"]
    assert len(argv) == 7
    inner = shlex.split(argv[6])
    assert inner[0] == "env" and "CLAUDE_CODE_CHILD_SESSION" in inner
    assert inner[-3:-1] == ["bash", "-lc"]
    assert shlex.split(inner[-1].partition("; fi; ")[2]) == ["exec", "claude", "--resume", "f11e", "--remote-control",
                                      "emotions", "--dangerously-skip-permissions"]


def test_start_script_refuses_a_host_logged_in_as_another_account(tmp_path: Path) -> None:
    r, argv = run_start(tmp_path, Origin("willow", "/home/m/emo", "f11e"), OTHER, ME)
    assert r.returncode == WRONG_ACCOUNT and argv == []
    assert f"logged in as account {OTHER}, not {ME}" in r.stderr


def test_start_script_refuses_a_host_not_logged_in(tmp_path: Path) -> None:
    r, argv = run_start(tmp_path, Origin("willow", "/home/m/emo", "f11e"), None, ME)
    assert r.returncode == WRONG_ACCOUNT and argv == []
    assert "account unknown" in r.stderr


def test_start_script_starts_when_the_transcript_names_no_owner(tmp_path: Path) -> None:
    r, argv = run_start(tmp_path, Origin("willow", "/home/m/emo", "f11e"), OTHER, None)
    assert r.returncode == 0 and argv[:2] == ["new-session", "-d"]


def test_tmux_name_is_a_valid_session_name() -> None:
    assert tmux_name("emotions", datetime(2026, 12, 7, 14, 32)) == "emotions-1432"
    assert tmux_name("a.b: c", datetime(2026, 12, 7, 9, 5)) == "a-b-c-0905"
    assert tmux_name("..", datetime(2026, 12, 7, 9, 5)) == "claude-0905"


def test_on_host_runs_locally_or_over_ssh() -> None:
    assert on_host("ash", "true", "ash") == ["sh", "-c", "true"]
    remote = on_host("cedar", "true", "ash")
    assert remote[0] == "ssh" and remote[-2:] == ["cedar", "true"]


def test_fleet_remembers_census_origins_across_runs(tmp_path: Path) -> None:
    state = tmp_path / "origins.json"
    cards = [card("cedar", CSE, "/home/m/r", "f263")]
    f = Fleet(cards=lambda: cards, state=state, run=lambda argv: pytest.fail("searched"),
              here="ash")
    assert f.census() == {CSE: Pane("cedar", "%1")}
    again = Fleet(cards=list, state=state, run=lambda argv: pytest.fail("searched"),
                  here="ash")
    assert again.locate(CSE) == Origin("cedar", "/home/m/r", "f263")


def test_fleet_searches_every_host_once_and_keeps_what_it_found(tmp_path: Path) -> None:
    asked: list[str] = []

    def run(argv: list[str]) -> str:
        host = "ash" if argv[0] == "sh" else argv[-2]
        asked.append(host)
        if host == "cedar":
            raise subprocess.CalledProcessError(255, argv)  # unreachable: skipped
        return "f11e\t/home/m/emo\n" if host == "willow" and CSE in argv[-1] else ""

    cards = [card("cedar", "cse_a", "/r", "a"), card("willow", "cse_b", "/s", "b")]
    f = Fleet(cards=lambda: cards, state=tmp_path / "o.json", run=run, here="ash")
    assert f.locate(CSE) == Origin("willow", "/home/m/emo", "f11e")
    assert sorted(asked) == ["ash", "cedar", "willow"]
    assert f.locate(CSE) == Origin("willow", "/home/m/emo", "f11e") and len(asked) == 3
    assert f.locate("cse_nowhere") is None


def test_fleet_start_runs_the_start_script_on_the_origin_host(tmp_path: Path) -> None:
    ran: list[list[str]] = []

    def run(argv: list[str]) -> str:
        ran.append(argv)
        return ""

    f = Fleet(cards=list, state=tmp_path / "o.json", run=run, here="ash")
    name = f.start(CSE, Origin("willow", "/home/m/emo", "f11e"), "emotions",
                   datetime(2026, 12, 7, 14, 32))
    assert name == "emotions-1432"
    assert ran[0][0] == "ssh" and ran[0][-2] == "willow"
    assert "claude --resume f11e" in ran[0][-1]


def test_find_script_finds_a_transcript_in_another_config_dir(tmp_path: Path) -> None:
    write_transcript(tmp_path, "-home-m-emo", "f11e", CSE, ["/home/m/emo"], ".claude-work")
    write_transcript(tmp_path, "-home-m-x", "aaaa", "cse_other", ["/home/m/x"])
    assert parse_found("h", run_find(tmp_path, CSE)) == Origin("h", "/home/m/emo", "f11e",
                                                               str(tmp_path / ".claude-work"))


def test_config_of_a_transcript_path() -> None:
    assert config_of("/home/m/.claude-work/projects/-r/x.jsonl") == "/home/m/.claude-work"
    assert config_of("/home/m/.claude/projects/-r/x.jsonl") == ""
    assert config_of("/elsewhere/x.jsonl") == ""
    cards = [card("cedar", CSE, "/r", "s", "/home/m/.claude-work/projects/-r/f263.jsonl")]
    assert origins_from_cards(cards)[CSE].config == "/home/m/.claude-work"


def test_origins_saved_before_config_dirs_still_load(tmp_path: Path) -> None:
    state = tmp_path / "origins.json"
    state.write_text(json.dumps({CSE: {"host": "h", "cwd": "/r", "session": "s"}}))
    f = Fleet(cards=list, state=state, run=lambda argv: pytest.fail("searched"), here="h")
    assert f.locate(CSE) == Origin("h", "/r", "s", "")


def test_start_runs_under_the_config_dir_of_the_transcript_and_checks_its_login(
        tmp_path: Path) -> None:
    (tmp_path / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": OTHER}}))
    o = Origin("willow", "/home/m/emo", "f11e", str(tmp_path / ".claude-work"))
    r, argv = run_start(tmp_path, o, ME, ME, config=".claude-work")
    assert r.returncode == 0, r.stderr
    inner = shlex.split(argv[6])
    assert f"CLAUDE_CONFIG_DIR={tmp_path / '.claude-work'}" in inner


def test_start_refuses_a_config_dir_logged_in_as_another_account(tmp_path: Path) -> None:
    o = Origin("willow", "/home/m/emo", "f11e", str(tmp_path / ".claude-work"))
    r, argv = run_start(tmp_path, o, OTHER, ME, config=".claude-work")
    assert r.returncode == WRONG_ACCOUNT and argv == []
    assert f"{tmp_path / '.claude-work'} is logged in as account {OTHER}, not {ME}" in r.stderr


def test_start_under_the_default_dir_unsets_an_inherited_config_dir(tmp_path: Path) -> None:
    _, argv = run_start(tmp_path, Origin("h", "/home/m/emo", "f11e"), ME, ME)
    inner = shlex.split(argv[6])
    assert "CLAUDE_CONFIG_DIR" in inner and inner[inner.index("CLAUDE_CONFIG_DIR") - 1] == "-u"


@pytest.mark.parametrize("inside", [True, False])
def test_start_under_the_default_dir_names_it_only_where_it_holds_its_claude_json(
        tmp_path: Path, inside: bool) -> None:
    if inside:  # ~/.claude.json is then blocked, and claude without the variable stops there
        (tmp_path / ".claude").mkdir()
        (tmp_path / ".claude" / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"accountUuid": ME}}))
    r, argv = run_start(tmp_path, Origin("h", "/home/m/emo", "f11e"), OTHER if inside else ME, ME)
    assert r.returncode == 0, r.stderr
    (tmp_path / "bin" / "claude").write_text('#!/bin/sh\necho "DIR=$CLAUDE_CONFIG_DIR"\n')
    (tmp_path / "bin" / "claude").chmod(0o755)
    cmd = shlex.split(argv[6])
    cmd[-2] = "-c"  # a login shell would reset the PATH that finds the stub
    env = {**os.environ, "HOME": str(tmp_path), "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
    out = subprocess.run(cmd, env=env, capture_output=True, text=True, check=True).stdout
    assert out == (f"DIR={tmp_path / '.claude'}\n" if inside else "DIR=\n")
