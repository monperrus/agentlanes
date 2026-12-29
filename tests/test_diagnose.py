"""The probe runs for real here, against a fake HOME; the verdicts read its facts."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from agentlanes._diagnose import PROBE, SSH_FAILED, diagnose, said_in_pane, verdict
from agentlanes._restart import Fleet, Origin

CSE = "cse_01Example00000000000000A"
LOCAL = "f11e0000-0000-0000-0000-000000000000"


def own_start() -> str:
    return Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]


def session_file(home: Path, pid: int, start: str, bridge: str = CSE) -> None:
    d = home / ".claude" / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{pid}.json").write_text(json.dumps({
        "pid": pid, "procStart": start, "sessionId": "other", "status": "idle",
        "updatedAt": 1797800000000, "version": "2.1.353",
        "bridgeSessionId": "session_" + bridge.removeprefix("cse_")}))


def transcript(home: Path, lines: list[dict[str, Any]]) -> None:
    d = home / ".claude" / "projects" / "-r"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{LOCAL}.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))


def probe(home: Path) -> dict[str, Any]:
    env = {**os.environ, "HOME": str(home), "PROBE_URL": "http://127.0.0.1:9/"}
    out = subprocess.run(["python3", "-c", PROBE, CSE, LOCAL, ""], env=env,
                         capture_output=True, text=True, check=True).stdout
    facts: dict[str, Any] = json.loads(out)
    return facts


def test_a_live_process_is_found_by_its_bridge_id_and_says_do_not_start(tmp_path: Path) -> None:
    session_file(tmp_path, os.getpid(), own_start())
    facts = probe(tmp_path)
    assert [p["alive"] for p in facts["procs"]] == [True]
    assert facts["net"] and facts["net"] != "ok", "port 9 refuses: the network probe fails"
    d = verdict("ash", facts)
    assert d.alive and d.headline.startswith("🟡 alive but disconnected")
    assert "does not reach api.anthropic.com" in d.headline


def test_a_reused_pid_is_not_the_process(tmp_path: Path) -> None:
    session_file(tmp_path, os.getpid(), "1")  # same pid, another start time
    facts = probe(tmp_path)
    assert [p["alive"] for p in facts["procs"]] == [False]
    assert facts["net"] is None, "no network probe without a live process"


def test_a_session_file_left_behind_means_killed_and_the_last_error_shows(tmp_path: Path) -> None:
    session_file(tmp_path, 2**22 + 7, "5")  # above pid_max: no such process
    session_file(tmp_path, 2**22 + 8, "5", bridge="cse_another")  # not this session
    transcript(tmp_path, [
        {"type": "assistant", "isApiErrorMessage": True, "timestamp": "2026-12-20T10:00:00Z",
         "message": {"content": [{"type": "text", "text": "API Error: 401 OAuth expired"}]}},
        {"type": "user", "timestamp": "2026-12-20T10:01:00Z"},
        "not json",  # type: ignore[list-item]  # a line that is no object
    ])
    facts = probe(tmp_path)
    assert len(facts["procs"]) == 1
    d = verdict("ash", facts)
    assert not d.alive and d.headline.startswith("💀")
    text = d.text()
    assert "last entry user" in text and "401 OAuth expired" in text


def test_no_session_file_is_a_clean_exit_and_a_reboot_after_it_says_so(tmp_path: Path) -> None:
    transcript(tmp_path, [{"type": "user", "timestamp": "2026-12-20T10:01:00Z"}])
    facts = probe(tmp_path)
    assert facts["procs"] == [] and facts["boot"]
    assert verdict("b", facts).headline.startswith("⏹ exited")
    facts["boot"] = facts["transcript"]["mtime"] + 60
    assert verdict("b", facts).headline.startswith("🔄 b rebooted")


def test_nothing_on_the_host(tmp_path: Path) -> None:
    assert verdict("b", probe(tmp_path)).headline.startswith("❔ no trace of it on b")


class Answering(Fleet):
    def __init__(self, tmp: Path, answer: object) -> None:
        super().__init__(cards=list, state=tmp / "o.json", run=self._answer, here="ash")
        self.origins[CSE] = Origin("willow", "/r", LOCAL)
        self.answer = answer

    def _answer(self, argv: list[str]) -> str:
        if argv[0] != "ssh":  # the search for the transcript, here: nothing
            return ""
        assert "willow" in argv
        if isinstance(self.answer, BaseException):
            raise self.answer
        return str(self.answer)


@pytest.mark.parametrize(("answer", "head"), [
    (subprocess.CalledProcessError(SSH_FAILED, ["ssh"], "", "ssh: connect: No route to host\n"),
     "🔌 willow does not answer (ssh: connect: No route to host)"),
    (subprocess.TimeoutExpired(["ssh"], 120), "🔌 willow did not answer in time"),
    (subprocess.CalledProcessError(127, ["ssh"], "", "python3: not found\n"),
     "❔ the probe failed on willow: python3: not found"),
    ("garbage", "❔ the probe on willow said: garbage"),
    (json.dumps({"procs": [], "transcript": None}), "❔ no trace of it on willow"),
])
def test_diagnose_says_what_the_host_did(tmp_path: Path, answer: object, head: str) -> None:
    assert diagnose(Answering(tmp_path, answer), CSE).headline.startswith(head)


def test_diagnose_without_a_known_host(tmp_path: Path) -> None:
    fleet = Answering(tmp_path, "")
    fleet.origins.clear()
    assert diagnose(fleet, CSE).headline.startswith("❔ no transcript bound to it on ash")


PANE = ["  │ ● Remote Control disconnected — OAuth token unavailable — run             │",
        "  │   /login to restore Remote Control                                        │",
        "  │                                    ✔ Update installed · restart to apply  │",
        "─" * 40 + " hazelbranch ops ─", "❯"]


def test_claude_codes_own_reason_from_its_pane_leads_the_verdict() -> None:
    assert said_in_pane(PANE) == ("Remote Control disconnected — OAuth token unavailable — "
                                  "run /login to restore Remote Control")
    assert said_in_pane(["❯", "  ⏵⏵ bypass permissions on", "/rc"]) == ""
    assert said_in_pane([PANE[0], PANE[1], *PANE[3:]]).endswith("restore Remote Control")
    facts = {"procs": [{"pid": 1, "alive": True, "net": "ok", "pane": {
        "id": "%101", "dead": False, "command": "claude", "tail": PANE}}], "net": "ok"}
    head = verdict("hazelbranch", facts).headline
    assert head.startswith("🔑 login required, alive")
    assert "its pane says: Remote Control disconnected — OAuth token unavailable" in head
    assert head.endswith("Reconnect it in its pane.")


def test_a_dead_session_whose_last_words_were_a_login_error_needs_a_login() -> None:
    def facts(err_at: str) -> dict[str, Any]:
        return {"procs": [], "transcript": {
            "file": "t", "mtime": 1.0, "last": {"type": "assistant", "timestamp": "T2"},
            "error": {"text": "Please run /login · API Error: 401", "timestamp": err_at}}}
    d = verdict("b", facts("T2"))
    assert d.icon == "🔑" and not d.alive
    assert verdict("b", facts("T1")).icon == "⏹", "an old login error, since worked again"


def test_a_setup_token_session_is_told_it_needs_a_full_login() -> None:
    """What Claude Code 2.1 prints on /remote-control when run with a setup-token token."""
    tail = ["❯ /remote-control",
            ("  ⎿  Remote Control requires a full-scope login token. Long-lived tokens (from "
            "claude setup-token or CLAUDE_CODE_OAUTH_TOKEN) are"),
            ("     limited to inference-only for security reasons. Run claude auth login to use "
            "Remote Control."), "─" * 40]
    assert said_in_pane(tail).startswith("Remote Control requires a full-scope login token")
    facts = {"procs": [{"pid": 1, "alive": True, "pane": {
        "id": "%1", "dead": False, "command": "claude", "tail": tail}}], "net": "ok"}
    assert verdict("r", facts).icon == "🔑"


def test_a_login_message_left_in_the_pane_after_the_host_logged_in_again() -> None:
    tail = ["● Remote Control disconnected — OAuth token unavailable — run /login", "─" * 9]
    proc = {"pid": 1, "alive": True, "pane": {"id": "%1", "dead": False, "command": "claude",
                                               "tail": tail}}
    back = {"ok": True, "written": 1797830000.0}
    d = verdict("r", {"procs": [proc], "net": "ok", "login": back})
    assert d.icon == "🟡" and "logged in again" in d.headline and "/remote-control" in d.headline
    d = verdict("r", {"procs": [{**proc, "env_token": True}], "net": "ok", "login": back})
    assert d.icon == "🔑" and "without that variable" in d.headline
    assert verdict("r", {"procs": [proc], "net": "ok",
                         "login": {"ok": False, "written": 1.0}}).icon == "🔑"


def test_an_old_login_error_does_not_need_a_login_once_logged_in_again() -> None:
    t = {"file": "t", "mtime": 1.0, "last": {"type": "assistant", "timestamp": "2026-12-20T10:00:00Z"},
         "error": {"text": "Please run /login", "timestamp": "2026-12-20T10:00:00Z"}}
    assert verdict("b", {"procs": [], "transcript": t}).icon == "🔑"
    later = {"ok": True, "written": datetime(2026, 12, 21).timestamp()}
    assert verdict("b", {"procs": [], "transcript": t, "login": later}).icon != "🔑"


def test_the_probe_reads_the_login_state_never_the_token(tmp_path: Path) -> None:
    d = tmp_path / ".claude"
    d.mkdir()
    (d / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "sk-ant-oat-SECRET", "refreshToken": "sk-ant-ort-SECRET"}}))
    env = {**os.environ, "HOME": str(tmp_path)}
    out = subprocess.run(["python3", "-c", PROBE, CSE, LOCAL, ""], env=env,
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out)["login"]["ok"] is True and "SECRET" not in out
    (d / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "", "refreshToken": ""}}))
    assert json.loads(subprocess.run(["python3", "-c", PROBE, CSE, LOCAL, ""], env=env,
                      capture_output=True, text=True, check=True).stdout)["login"]["ok"] is False


def test_gone_only_when_no_process_can_bring_the_session_back() -> None:
    mine = {"pid": 1, "alive": True, "bridgeSessionId": "session_a"}
    assert not verdict("b", {"procs": [mine], "net": "ok"}, "cse_a").gone
    unlinked = {**mine, "bridgeSessionId": None}
    assert not verdict("b", {"procs": [unlinked], "net": "ok"}, "cse_a").gone
    moved = verdict("b", {"procs": [{**mine, "bridgeSessionId": "session_b"}], "net": "ok"}, "cse_a")
    assert moved.gone and moved.alive, "resumed as another session: archived, never started twice"
    assert verdict("b", {"procs": [{**mine, "alive": False}]}, "cse_a").gone
    assert verdict("b", {"procs": []}, "cse_a").gone
