# What the TUI speaks on each lane

A lane is the way the TUI reaches the sessions of one harness. Claude Code sessions go over
claude.ai (`ClaudeLane`) or, when they are not on Remote Control, their tmux pane (`PaneLane`);
this document is about the other lanes: Codex and agentknit, then ACP, [at the end](#acp). Each uses what its harness already offers: nothing here is a protocol of
this project. The code is [`agentlanes/_lanes.py`](agentlanes/_lanes.py); when this document and the
code disagree, the code is right and this document is wrong.

| Lane | Sessions listed from | Transcript read from | Message sent with |
|---|---|---|---|
| Codex | the fleet census | the rollout file, `~/.codex/sessions/…/rollout-*.jsonl` | `codex queue --thread ID --message TEXT --resume` |
| agentknit | the fleet census | the session journal, `~/.local/share/agent_probe/<model>/<sid>_journal.jsonl` | one `send` request on the session's control socket |

## What a lane serves

A session of these two lanes can be listed, read and sent to. Every other key of the TUI is for Claude
sessions and is refused with a message: interrupt (`i`), rename (`e`), archive (`x`), start
again (`s`), open on claude.ai (`o`), and the answers to permission prompts and questions
(`y`, `n`). A lane session is never archived by the TUI and leaves the list when the census
no longer lists it.

## Activity and state

Every 15 s and after each census, one `stat` per host and lane gives when each transcript file was last
written: that is the session's latest activity, which places it in the list and fills its
`idle` time. A transcript written to since the last look is read again: ⚙️ while its turn
runs, ❓ when the turn ended with a question that has an id, else ✅. A session whose host does
not answer keeps what was last seen of it; one never seen is placed by its start and shows ⚙️.

A host reached only through agent-bridge gets one signed request per
session instead, `{"op": "read", "harness": "codex"|"agentknit", "session": ID, "since": AT}`. It
answers `{"at": AT, "tail": TEXT}`: when the transcript was last written (epoch seconds) and its
last 256 KiB, left out when nothing was written since. The transcript pane reads it the same way.
Sending to such a session is not possible.

## The census card

The Codex and agentknit lanes find their sessions in the agent cards of the fleet census
(`~/bin/agents.py list --scope operator --json`, run at start and every 5 min). A lane never
runs the census itself: one takes 15 to 45 s over ssh to every host, and the list is drawn
on the UI thread, so a lane that ran its own would freeze the TUI on every poll. The lanes
list from the cards of the census the TUI ran for its session → pane map, so they are not
listed with `--send-via api`, which runs no census. The census lists a card only while a
process runs the session, so every card of these two harnesses stands for a live session.

The program is any that answers this command: one JSON array of cards, or an object with that array
under `agents`, on stdout. Exit status 0, or 3 when some hosts failed and the cards are good all
the same. A card is an A2A agent card; a field that is missing is taken as not known. Fields common to all harnesses:

| Field | Value | Used for |
|---|---|---|
| `name` | | the row's title, except on Remote Control, where claude.ai has it |
| `supportedInterfaces[].url` | `tmux://<host>/<target>?pane=%25<N>&socket=<path>` | the tmux pane; `socket` left out for the default server |
| `x-fleet.host`, `x-fleet.cwd` | | where it runs, and which hosts there are |
| `x-fleet.started_at` | ISO 8601 | its age |
| `x-fleet.sandbox_activated`, `sandbox_type`, `sandbox_profile` | `true` or `false`, `nono`, `secure` | the security level |

### Claude Code

| Field | Value | Used for |
|---|---|---|
| `x-fleet.harness` | `claude` | telling a session that has only a pane |
| `supportedInterfaces[].url` | `claude-remote-control://session_<id>`, when on Remote Control | the session `cse_<id>` of claude.ai |
| `x-fleet.pid`, `x-fleet.session` | the process, and its local session id | required without Remote Control: checked before typing |
| `x-fleet.read[]` | `{"means": "claude-transcript", "address": "<transcript path>", "host": "<host>"}` | starting it again |

A session on Remote Control:

```json
[{"name": "watch",
  "supportedInterfaces": [
    {"url": "claude-remote-control://session_01Example"},
    {"url": "tmux://ash/main:0.0?pane=%251"}],
  "x-fleet": {"harness": "claude", "host": "ash", "cwd": "/home/robert/watch", "pid": 4242,
              "session": "f2630000-0000-4000-8000-000000000000", "started_at": "2026-12-27T17:00:00+0100"}}]
```

### Codex

| Field | Value | Used for |
|---|---|---|
| `supportedInterfaces[].url` | `codex-queue://<host>/<user>/<thread uuid>` | the session's id and host |
| `x-fleet.read[]` | `{"means": "codex-rollout", "address": "<rollout path>", "host": "<host>"}` | the transcript |
| `x-fleet.cwd`, `x-fleet.started_at` | | the row's summary and age |
| `supportedInterfaces[].url` | `tmux://…?pane=…`, when the session has a pane | kept for the row; nothing is typed into it |

A card with a `codex-queue` interface but no `codex-rollout` read entry is not listed: it
could be neither read nor told from another session of the same thread.

### agentknit

| Field | Value | Used for |
|---|---|---|
| `supportedInterfaces[].url` | `agentknit-control://<host>/<user>//<socket path>` | the control socket's path on its host |
| `x-fleet.session` | the session id | the row's id |
| `x-fleet.backend` | the model, `unknown` when the session's record has none | the model under the message box |
| `x-fleet.read[]` | `{"means": "agentknit-journal", "address": "<journal path>", "host": "<host>"}` | the transcript |

The socket's path starts with `/`, so the URL has two slashes after the user:
`agentknit-control://ash/robert//home/robert/.local/share/agent_probe/m/sid_control.sock`.
The path is read after percent-decoding. The session id is `x-fleet.session`; without it, the
socket's file name without `_control.sock` is used.

A card with no `agentknit-control` interface is not listed: a session started without
`--control-socket` has none, so nothing could be sent to it. A session whose journal is not
in the card is listed and reads as an empty transcript.

## Reading

The last 256 KiB of the transcript file are read on the session's host (`tail -c`, over
ssh under the name the TUI gives that host, when it is another machine) each time the TUI
polls, and shown whole: the transcript is not paged backwards. A file that is gone reads as
empty. A host that accepts no ssh from here is not read: the TUI says that it is not
reachable from here.

### Codex rollout

One JSON record per line. Shown:

| Record | Shown as |
|---|---|
| `response_item` with `payload.type` `message`, role `user` | 📱 you: the `input_text` parts, when the record is what the operator typed (see below) |
| `response_item` with `payload.type` `message`, role `assistant` | Claude's text, as Markdown: the `output_text` parts |
| `response_item` with `payload.type` `function_call` or `custom_tool_call` | 🔧 the tool's name and its arguments (one line) |
| `response_item` with `payload.type` `function_call_output` or `custom_tool_call_output` | the result (3 lines) |
| `event_msg` with `payload.type` `task_complete` | ── end of turn |

Everything else is skipped: `session_meta`, `turn_context`, `reasoning` (its content is
encrypted), and messages of the `developer` role.

Codex also writes its own instructions into the rollout as messages of the `user` role
(`# AGENTS.md instructions`, `<environment_context>`). A record's
`internal_chat_message_metadata_passthrough.content_item_kinds` says which is which: what the
operator typed is `user.text`, and a record whose kinds are something else is not shown. A
rollout older than that mark has no kinds: its user messages are shown.

### agentknit journal

One JSON record per line. Shown:

| Record | Shown as |
|---|---|
| `turn_start` | 📱 you: its `task` |
| `message` with `msg.role` `assistant` and a text | Claude's text, as Markdown |
| `tool_start` | 🔧 the tool's name and the one argument that says what it does |
| `tool_end` | the result (3 lines) |
| `turn_end` | ── end of turn |

The user `message` that follows a `turn_start` is not shown again: it repeats the task, with
the harness's own lines added. A `message` that carries only `tool_calls` is not shown: the
`tool_start` records that follow say the same.

## Sending

A message typed in the TUI goes to the session as it is, as if the operator had typed it.
There is no sender header and no signature: the session cannot tell a message of the TUI
from one typed in its own terminal.

### Codex

On the session's host:

```
<codex> queue --thread <thread uuid> --message <text> --resume
```

`<codex>` is the real Codex CLI, found on the session's host as `wake.py` finds it there
(`wake.codex_exe`, beside `agents.py` on every fleet host): `$WAKE_CODEX` (a command line)
when set, else `codex.js` of the npm package run with `node`, else `~/.local/bin/codex`, else
the first `codex` on `PATH`. A wrapper around Codex is not used: it may add flags that
`queue` does not take. The CLI is never looked for on the machine the TUI runs on: the paths
found there exist on no other host.

`--resume` asks the local daemon to resume the thread. When that fails, `codex` warns and
still exits 0: the message is queued, and runs when the thread is next resumed.

### agentknit

On the session's host, one request line on the control socket, one reply line back
(agentknit's `control-protocol.md`, protocol version 1):

```
{"cmd": "send", "message": "<text>"}
{"ok": true, "id": 7}
```

A reply with `"ok": false` is a failure, and its `error` is shown. `{"ok": true}` means
queued: the message runs as the session's next turn, after the turn that runs if there is
one. It cannot interrupt a turn.

`/exit` and `/quit` are not sent as a message, which would run as a prompt, but as

```
{"cmd": "stop"}
{"ok": true}
```

The reply only means that the session was asked to exit, so the lane then asks for its `status`,
for up to 8 s: it is gone once the socket is, exits after its turn when it is `busy`, and has
ignored the request when it is idle and still there. The row of one that is gone is hidden at once;
a session resumed later has the same id and another `x-fleet.started_at`, and is listed.

## Limits

- `codex queue` reaches the threads of the account it runs as: a Codex session of another
  account on a host cannot be sent to.
- A turn that runs many tools can fill the 256 KiB read with tool calls and results alone.
  The transcript then shows no text until the turn ends.
- The model of a Codex session is not shown: the census card does not carry it.
- A lane session shows ❓ only for a question with an id (`Q4.1`) in the last message of its
  ended turn. One that waits on a permission prompt in the middle of a turn shows ⚙️.
- A message that fails to send is given back to the message box, with the reason.

## ACP

ACP is spoken on an agent's stdio, which belongs to the Harness Remote daemon that started it. The
lane ([`agentlanes/_acp.py`](agentlanes/_acp.py)) uses the daemon's HTTP API, with basic
authentication. Below `/v1/agents/<agent>`:

| What | Request |
|---|---|
| list, every 15 s | `GET /session`, and `GET /permission` for the open prompts |
| read | `GET /session/status`, then `GET /session/ID/message?limit=50` |
| send | `POST /session/ID/prompt_async` `{"parts": [{"type": "text", "text": TEXT}]}` |
| interrupt | `POST /session/ID/abort` |
| answer | `POST /permission/ID/reply` `{"reply": "once"\|"reject"}` |
| rename | `PATCH /session/ID` `{"title": TITLE}` |
| leave (`/exit`, `/quit`) | `GET /session/status`, then `POST /session/ID/abort` if a turn runs |

- `/exit` is never sent as a prompt. The API has no request that only ends a session: `DELETE
  /session/ID` also hides it from every client of the daemon for good, so it is not used. The lane keeps when you left
  the session, in `~/.local/state/ccremote-tui/acp-left.json`, and lists it again when it was used
  over 60 s later than that.
- `GET /v1/machine` names the agents. Listing the sessions of one that does not run starts it, so
  only agentknit and Claude Code are asked then; the others are listed while they run.
- The daemon does not mark the end of a turn: it is before each message of yours, and at the end
  of the transcript when the session is idle.
- A message waits for the first census: until then another process may be running the session, and
  two writers would fork it.
- The reason typed when refusing a prompt is not sent: the API has no place for it. The model is
  not shown.
