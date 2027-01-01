#!/usr/bin/env python3
"""What the end of a turn asks the operator: agentlanes' parser, and a Stop hook that keeps
endings parsable.

A question is a line with an id (`- Q4.1: merge?`). It counts anywhere after the last "Need
from you", unless "None." follows that label: then only in a line where a "?" comes after the
id (`None. Q4.1 is withdrawn` asks nothing). An id said to be settled (`Q4.1 and Q4.2 are
closed`, `Q4.1: None`) does not count, unless a "?" follows it in its line. In a message without
that label, it counts when the line starts with the id, has a "?" and is not under "Answers".

Run as a script, this file is a Claude Code Stop hook (JSON on stdin). It refuses, once per
turn, an ending that asks something `asks` does not see. Both sides are this file, so an
ending the hook lets through is one agentlanes reads the same way. It uses only the standard
library and imports nothing from agentlanes: it can be copied to a host alone.

    _ending.py --test "Shall I merge?"   # prints the verdict
"""

from __future__ import annotations

import json
import os
import re
import sys

QUESTION_ID = re.compile(r"\bQ\d+\.\d+\b")
_LABEL = re.compile(r"\bneed(?:ed)? from you\b", re.IGNORECASE)
_NONE = re.compile(r"\W*none\b\**\s*?(?:\.|$)", re.IGNORECASE | re.MULTILINE)
_ID_ASKED = re.compile(r"\bQ\d+\.\d+\b.*\?")
# Ids, and right after them that they are settled. Anything else counts as open: many requests
# have no "?" (`Q4.1: please run this`), and a missed one costs more than a needless ❓
_IDS = r"\bQ\d+\.\d+\b[`*]*(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+|\s*&\s*)[`*]*Q\d+\.\d+\b[`*]*)*"
_STATE = (r"(?:(?:now|both|all|already)\s+)*[`*]*(?:closed|withdrawn|answered|settled|resolved|moot"
          r"|obsolete|superseded|replaced|dropped|no longer (?:needed|relevant|open))\b[`*]*")
_SETTLED = re.compile(
    _IDS + r"(?:\s*\([^()\n]*\))?(?:"
    r"\s+(?:is|are|was|were|has been|have been)\s+" + _STATE +
    r"|\s*[:(]?\s*" + _STATE + r"(?=\s*(?:[.,;:)]|$))"  # not `Q4.1: closed issues remain`
    r"|\s*:\s*[`*]*none\b[`*]*\.?[`*]*[ \t]*$)(?!.*\?)", re.IGNORECASE | re.MULTILINE)
_ID_LINE = re.compile(r"^\W*Q\d+\.\d+\b.*\?", re.MULTILINE)
# The "Answers" section, up to the next label of the end-of-turn block
_ANSWERS = re.compile(r"^\W*answers\b\W*?(?:$|:).*?(?=^\W*(?:outcome|decisions|mental model|need)\b|\Z)",
                      re.IGNORECASE | re.MULTILINE | re.DOTALL)
_CODE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`", re.DOTALL)
_QUOTE = re.compile(r'"[^"\n]*"|“[^”\n]*”|^\s*>.*$', re.MULTILINE)
_URL = re.compile(r"https?://\S+")

REASON = (
    "Your last message asks the operator something their session list cannot detect, so the "
    "session would show as done. End the message again with the question in this form, one "
    "bullet per question, <turn> being the number of operator messages so far:\n\n"
    "- Need from you:\n  - Q<turn>.1: <question>?\n\n"
    "If you need no answer, write \"- Need from you: None\" and do not end on a question."
)


def names_open(text: str) -> bool:
    """Whether *text* names a question id without saying that it is settled."""
    return bool(QUESTION_ID.search(_SETTLED.sub("", text)))


def asks(text: str) -> bool:
    """Whether *text*, the last message of a turn, asks a question with an id."""
    labels = list(_LABEL.finditer(text))
    if labels:
        end = labels[-1].end()
        return bool(_ID_ASKED.search(text, end)) if _NONE.match(text, end) \
            else names_open(text[end:])
    return bool(_ID_LINE.search(_ANSWERS.sub("", text)))


def unseen_question(text: str) -> bool:
    """Whether *text* asks something `asks` does not see: a "?" after "Need from you", or in
    the last paragraph when there is no such label. Code, quotes and URLs do not count."""
    if asks(text):
        return False
    labels = list(_LABEL.finditer(text))
    tail = text[labels[-1].end():] if labels else _ANSWERS.sub("", text)
    tail = _URL.sub("", _QUOTE.sub("", _CODE.sub("", tail))).strip()
    return "?" in (tail if labels else re.split(r"\n\s*\n", tail)[-1])


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--test":
        text = sys.argv[2]
        print(json.dumps({"asks": asks(text), "blocked": unseen_question(text)}))
        return 0
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    if payload.get("stop_hook_active"):
        return 0  # asked once already this turn
    if os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk"):
        return 0  # `claude -p` and SDK runs: a program reads the answer, not the operator
    if unseen_question(payload.get("last_assistant_message") or ""):
        print(json.dumps({"decision": "block", "reason": REASON}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
