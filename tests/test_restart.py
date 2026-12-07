from __future__ import annotations

import json
import os
import shlex
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from ccrtui._restart import (
    Fleet,
    Origin,
    find_script,
    on_host,
    origins_from_cards,
    parse_found,
    start_script,
    tmux_name,
)
from ccrtui._tmux import Pane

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


def write_transcript(home: Path, folder: str, local: str, cse: str, cwds: list[str]) -> None:
    d = home / ".claude" / "projects" / folder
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


def test_start_script_resumes_in_tmux_with_a_login_shell_and_no_inherited_identity() -> None:
    o = Origin("willow", "/home/m/emo dir", "f11e")
    argv = shlex.split(start_script(o, "emotions", "emotions-1432"))
    assert argv[:7] == ["tmux", "new-session", "-d", "-s", "emotions-1432", "-c", "/home/m/emo dir"]
    inner = shlex.split(argv[7])
    assert inner[0] == "env" and "CLAUDE_CODE_CHILD_SESSION" in inner
    assert inner[-3:-1] == ["bash", "-lc"]
    assert shlex.split(inner[-1]) == ["exec", "claude", "--resume", "f11e", "--remote-control",
                                      "emotions", "--dangerously-skip-permissions"]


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
    name = f.start(Origin("willow", "/home/m/emo", "f11e"), "emotions",
                   datetime(2026, 12, 7, 14, 32))
    assert name == "emotions-1432"
    assert ran[0][0] == "ssh" and ran[0][-2] == "willow"
    assert "claude --resume f11e" in ran[0][-1]
