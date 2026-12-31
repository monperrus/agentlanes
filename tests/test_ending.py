"""The parser of end-of-turn questions, and the Stop hook built on it."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agentlanes._ending import asks, unseen_question

HOOK = Path(__file__).parent.parent / "agentlanes" / "_ending.py"


@pytest.mark.parametrize("text", [
    "- Need from you:\n  - Q9.1: Will you rotate?\n  - Q9.2: Which remote?",
    "**Need from you:**\n- `Q1.3` pick a colour",
    "Still need from you:\n- Q2.1: grant it?",
    "Still open:\n- Q1.1: Will you tell them to rotate?",
    "Q18.1 is still open: may I use it?",
    "❓ Q1.1: What task should I do?",
    "- Answers:\n  - Q1.2: this machine\n\n- Need from you:\n  - Q9.1: ok?",
    "- Need from you: None. Q3.1 is still open: may I use it?",
    "- Need from you: None new, Q3.1 is still open.",
    "- Need from you: None, except Q3.1.",
])
def test_asks(text: str) -> None:
    assert asks(text) and not unseen_question(text)


@pytest.mark.parametrize("text", [
    "", "Done.",
    "- Need from you: None",
    "- Need from you: None. Q56.1 is withdrawn until a capture supports it.",
    "**Need from you:** **None.** Q56.1 is withdrawn.",
    "- Need from you: Waiting for CI, eta 10:10 CET.",
    "- Decisions:\n  - Q3.1: took A, why not B?\n\n- Need from you: None",
    "- Answers:\n  - Q3.1 (which host?): cedar",
    "I closed Q3.1 as you said.",
    "It printed `ok?` and \"really?\".\n\nSee https://x.org/?a=1",
    "Why did it fail? The disk was full.\n\nFixed.",
])
def test_asks_nothing(text: str) -> None:
    assert not asks(text) and not unseen_question(text)


@pytest.mark.parametrize("text", [
    "- Need from you:\n  - Which remote should I use?",
    "Done.\n\nShall I merge?",
    "Need from you: None yet, but may I deploy?",
])
def test_question_the_parser_cannot_see(text: str) -> None:
    assert not asks(text) and unseen_question(text)


def run_hook(payload: str, **env: str) -> str:
    base = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_ENTRYPOINT"}
    return subprocess.run([sys.executable, str(HOOK)], input=payload, capture_output=True,
                          text=True, check=True, env={**base, **env}).stdout


def test_hook_protocol() -> None:
    bad = {"last_assistant_message": "Shall I merge?"}
    out = json.loads(run_hook(json.dumps(bad)))
    assert out["decision"] == "block" and "Need from you" in out["reason"]
    assert run_hook(json.dumps({**bad, "stop_hook_active": True})) == ""
    assert run_hook(json.dumps(bad), CLAUDE_CODE_ENTRYPOINT="sdk-cli") == ""
    assert run_hook(json.dumps({"last_assistant_message": "- Q1.1: merge?"})) == ""
    assert run_hook("not json") == run_hook("") == ""
