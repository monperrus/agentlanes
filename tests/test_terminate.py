"""The script runs for real here, on throwaway processes, against a fake HOME."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from agentlanes._restart import Fleet, Origin
from agentlanes._terminate import TERMINATE, NotTerminated, terminate

CSE, LOCAL = "cse_01Example00000000000000A", "f11e0000-0000-0000-0000-000000000000"
Proc = subprocess.Popen[str]
STUBBORN = ("import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('up', flush=True); time.sleep(60)")


@pytest.fixture
def proc() -> Iterator[Proc]:
    yield from _spawn("print('up', flush=True); import time; time.sleep(60)")


@pytest.fixture
def stubborn() -> Iterator[Proc]:
    yield from _spawn(STUBBORN)


def _spawn(code: str) -> Iterator[Proc]:
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert p.stdout and p.stdout.readline() == "up\n"
    yield p
    p.kill()
    p.wait()
    p.stdout.close()


def session_file(home: Path, pid: int, bridge: str | None = CSE, local: str = "other",
                 start: str | None = None) -> None:
    d = home / ".claude-work" / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    start = start or Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    (d / f"{pid}.json").write_text(json.dumps({
        "pid": pid, "procStart": start, "sessionId": local,
        "bridgeSessionId": bridge and "session_" + bridge.removeprefix("cse_")}))


def run(home: Path, grace: float = 5) -> dict[str, list[int]]:
    out = subprocess.run([sys.executable, "-c", TERMINATE, CSE, LOCAL, str(grace)],
                         env={"HOME": str(home)}, capture_output=True, text=True, check=True)
    said: dict[str, list[int]] = json.loads(out.stdout)
    return said


def test_the_process_of_the_session_is_ended(tmp_path: Path, proc: Proc) -> None:
    session_file(tmp_path, proc.pid)
    assert run(tmp_path) == {"ended": [proc.pid], "left": []}
    assert proc.wait(1) == -15


def test_a_process_ignoring_sigterm_is_killed(tmp_path: Path, stubborn: Proc) -> None:
    session_file(tmp_path, stubborn.pid)
    assert run(tmp_path, grace=0.3)["ended"] == [stubborn.pid]
    assert stubborn.wait(1) == -9


def test_the_same_conversation_with_its_link_down_is_ended(tmp_path: Path, proc: Proc) -> None:
    session_file(tmp_path, proc.pid, bridge=None, local=LOCAL)
    assert run(tmp_path)["ended"] == [proc.pid]


@pytest.mark.parametrize("other", [
    {"bridge": "cse_other"}, {"bridge": "cse_other", "local": LOCAL}, {"bridge": None},
    {"start": "1"}])  # another start time: the pid was reused
def test_any_other_process_is_left_alone(tmp_path: Path, proc: Proc,
                                         other: dict[str, str]) -> None:
    session_file(tmp_path, proc.pid, **other)
    assert run(tmp_path) == {"ended": [], "left": []}
    assert proc.poll() is None


class Host(Fleet):
    def __init__(self, tmp: Path, answer: str | Exception, known: bool = True) -> None:
        super().__init__(cards=list, state=tmp / "o.json", run=self._answer, here="ash")
        self.hosts = {"willow"}
        if known:
            self.origins[CSE] = Origin("willow", "/r", LOCAL)
        self.answer = answer

    def _answer(self, argv: list[str]) -> str:
        if argv[0] != "ssh":  # this host: no transcript, no process
            return NONE if "SIGTERM" in argv[-1] else ""
        if "SIGTERM" not in argv[-1]:
            return ""
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


NONE = '{"ended": [], "left": []}'


def test_what_was_done_is_said(tmp_path: Path) -> None:
    ended = Host(tmp_path, '{"ended": [42], "left": []}')
    assert terminate(ended, CSE, connected=True) == "ended pid 42 on willow"
    assert terminate(Host(tmp_path, NONE), CSE, connected=False) == "no process ran it on willow"
    nowhere = Host(tmp_path, NONE, known=False)
    assert terminate(nowhere, CSE, connected=False) == "no process ran it on ash, willow"


def test_a_session_without_transcript_is_ended_wherever_it_runs(tmp_path: Path) -> None:
    fleet = Host(tmp_path, '{"ended": [42], "left": []}', known=False)
    assert terminate(fleet, CSE, connected=True) == "ended pid 42 on willow"


def test_hosts_that_did_not_answer_are_named(tmp_path: Path) -> None:
    down = Host(tmp_path, subprocess.CalledProcessError(255, ["ssh"], "", "No route\n"), known=False)
    assert terminate(down, CSE, connected=False) == (
        "no process ran it on ash, willow; no answer from willow: No route")


@pytest.mark.parametrize(("answer", "known", "connected", "why"), [
    (subprocess.CalledProcessError(255, ["ssh"], "", "No route to host\n"), True, False,
     "willow: No route to host"),
    (subprocess.TimeoutExpired(["ssh"], 120), True, False, "timed out"),
    ("garbage", True, False, "Expecting value"),
    ('{"ended": [], "left": [42]}', True, True, "pid 42 on willow survived"),
    (NONE, True, True, "no process runs it on willow"),
    (NONE, False, True, "no process runs it on ash, willow"),
    (subprocess.TimeoutExpired(["ssh"], 120), False, True, "timed out"),
])
def test_a_process_not_known_to_be_gone_is_an_error(
        tmp_path: Path, answer: str | Exception, known: bool, connected: bool, why: str) -> None:
    with pytest.raises(NotTerminated, match=why):
        terminate(Host(tmp_path, answer, known), CSE, connected)
