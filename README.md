# agentlanes

The coding agents that already run on your machines, whoever started them, in one list: those that need you on top,
and one way to read, answer, message and interrupt them all. It starts no server and owns no agent: quit it, and they all go on.

- `ccremote-tui`, a terminal UI: what most of this page is about.
- `agentlanes`, the Python library under it, for your scripts and your agents: see [Development](#development).

It finds Claude Code sessions, on **Remote Control** (the ones you see in the Claude app /
claude.ai/code) or only in a tmux pane, Codex and agentknit sessions, and the agents of a Harness
Remote daemon. Each is reached over a [lane](#lanes). Built on [`ccremote`](https://github.com/monperrus/claude-remote-control)
(unofficial, reverse-engineered API of claude.ai).

```
git clone https://github.com/monperrus/claude-remote-control  # ccremote, looked for in ../claude-remote-control
git clone https://github.com/monperrus/agentlanes && cd agentlanes
uv tool install .
uv tool upgrade ccremote-tui --reinstall-package ccremote-tui     # after a change here: it is a copy
ccremote-tui [--interval 5] [--history 100] [--credentials PATH] [--platform NAME]
             [--send-via tmux|api] [--acp URL]
```

Needs the claude.ai logins of Claude Code (`.credentials.json`, with its trusted-device
token: transcripts, interrupts, answers and archiving require it), see [Accounts](#accounts). The ACP agents need a
password in the keyring, see [there](#acp-agents-through-harness-remote).

### The fleet census

`~/bin/agents.py` is a program that lists the agents running on every host. It is not part of this
repository, and optional. [PROTOCOL.md](PROTOCOL.md#the-census-card) says what it has to print, to write your own.

Without it, the Claude Code sessions on Remote Control, whatever their host, and the ACP agents are listed,
read and written to: messages go over claude.ai (`--send-via api`). Missing are Codex, agentknit, the
Claude Code sessions that have only a tmux pane, slash commands, the security level, and the accounts
and hosts other than this one's. A line below the list says so. It also says when the first census is not done
yet (it takes about 30 s) and when the last one failed: sessions may be missing then.

## Lanes

A lane is one way to reach sessions. The line under the message box names the lane of the
highlighted one (`🔌`). A key that a lane does not serve is refused with the reason.

| Lane | Read | Send, on this host | Send, on another host | `i` | `y` `n` | `e` | `x` `s` `o` |
|---|---|---|---|---|---|---|---|
| `claude remote control` | transcript | tmux pane (1) | tmux pane over ssh (1) (2) | ✅ | ✅ | ✅ | ✅ |
| `claude tmux pane` | the pane's screen | tmux pane | tmux pane over ssh (2) | ✅ | ✅ keys in the pane | – | – |
| `codex` | transcript | `codex queue` | the same over ssh (3) | – | – | – | – |
| `agentknit` | transcript | control socket | the same over ssh (3) | – | – | – | – |
| `acp` | transcript | HTTPS | HTTPS | ✅ | ✅ (4) | ✅ (4) | – |

1. The session's pane has to be known; with `--send-via api`, over claude.ai instead, without a pane.
2. On a host that accepts no ssh, through [agent-bridge](#sending-messages).
3. Not on a host reached only through agent-bridge, which reads these transcripts but sends nothing.
4. For the agents that ask, and that can be renamed: agentknit does neither.

`c` moves a session from `claude tmux pane` to `claude remote control`, which serves everything.

## Accounts

An account sees only its own Remote Control sessions, so the TUI lists every account
Claude Code is logged in as: each config dir (`~/.claude`, or any `~/.claude*` used as
`CLAUDE_CONFIG_DIR`) holding a `.credentials.json`, with its account in `.claude.json`
`oauthAccount` (for `~/.claude` without one, in `~/.claude.json`). This host's dirs come first (`~/.claude`
before the others), then the census hosts', over ssh; one account is used through the
first dir found that has a token (a logout may leave an empty one). In a sandbox that cannot list `~`,
the dirs tried are `~/.claude`, `$CLAUDE_CONFIG_DIR` and the names found on the other hosts. Accounts are found again after each census, which may know new hosts;
an account stays while its host misses the census or does not answer, and goes once
its host answers without it (logged out).
`--send-via api` runs no census: only this host's accounts.

A remote account's credentials are read over ssh, kept in memory and read again 5 min
before their `expiresAt`. The TUI never refreshes a token (that would rotate the refresh
token and log that Claude Code out): an account whose host runs no Claude Code lets its
token expire, and the TUI says once that its listing fails. `--credentials PATH` lists
only that file's account.

## Configuration file

`~/.config/agentlanes/config.toml` holds what is particular to this machine. All of it is optional:

```toml
[acp]
url = "https://harness.example.org"  # Harness Remote daemon whose agents are listed; none by default

[bridge]
hosts = ["laptop"]  # hosts that accept no ssh from this one: reached through agent-bridge
```

## Screen

- Left: the sessions that need you (❓) at the top, then all others, the latest activity first,
  whatever runs them, reordered at each poll. The activity of a Remote Control session is the end of its last turn
  (`external_metadata.turn.ended_at`; the last event for a session the API gives none).
  The first column is one icon, with 🔒 below it when the session runs in a sandbox (see [Security level](#security-level)). A session connected to claude.ai (a Claude Code process
  runs it) shows its state: ❓ needs your attention (an open permission
  prompt or question, or a turn that ended asking you something), ❌ failed, ⏳ waiting on
  something it started (CI, a wake, a job), ⚙️ running, ✅ done, 🆕 nobody wrote to it yet, ❔ a state this TUI does not know, 💤 a
  Codex or agentknit session remembered from the last start (see Other harnesses). The state comes from Claude
  Code's end-of-turn classifier, which files some turns that ask you something as waiting
  or done: a ⏳ or ✅ session whose last message asks a question with an id (`Q4.1`) shows
  as ❓, as does a ⏳ one whose summary has an id. A question is an id after "Need from
  you" (after "Need from you: None.", only an id with a "?" later in its line; never one said to be settled, as in "Q4.1 is closed") or, without that label, a line that starts with an id and has a "?", outside
  "Answers". See [Stop hook](#stop-hook) to make agents ask that way.
  📦 = archived. A disconnected session is not listed (see Disconnected sessions). Each session takes two lines, so that the list stays narrow: its title, and below it the harness that runs it (`claude`, `codex`, `agentknit`, or another agent of Harness Remote), then whose and where: `hazelbranch@willow` = the account
  (its email's local part without any `+tag`, shown with several accounts) and the host the session runs or
  last ran on (known from the census). On the right, `idle` = since its last event, and below it `age` = since created.
  Live sessions that are not on Remote Control are listed too (the census finds them; claude.ai
  and the phone do not show them): the right side is then their tmux screen. When it asks
  something (❓), `y` picks option 1 if that is Yes, `n` presses Esc, and sending a number
  picks that option; nothing is pressed if the pane shows another prompt by then. A dialog without
  numbers ("Trust this folder?") can only be left with `n`: answer it in its terminal. Messages
  are typed into the pane. Archive, rename and open need Remote Control: `c` types `/rc` into
  the pane, waits until claude.ai lists the session, and only then drops the row of the pane.
  Nothing is typed while the pane asks something. Not listed with `--send-via api`, which runs no census.
- Left, bottom: the quota of each account, read every 5 min:
  `📊 robert2  5h  37% 2h30m  week  80% 1d4h` = how much of the 5-hour and weekly windows is
  used (green, yellow from 50%, red from 80%) and the time left until each resets. `?` = that
  window has reset since the last read. Grey with `⚠️ old` = the last read failed, these are the
  figures before it; `❌` = no figures yet, and why. Same source and colors as the genmonkit
  panel `claude-genmon.py`.
- Right, top: the highlighted session's state, account (with several) and its
  `post_turn_summary`.
- Right, below: its transcript, polled every `--interval` s: 📱 you (any client), 🔀 messages from
  other sessions, ⌨️ prompts typed in the terminal, Claude's text as Markdown,
  💭 its thinking where readable (progress notes, or summaries when the session's Claude Code
  has `"showThinkingSummaries": true` in its `settings.json`; the rest is encrypted, not shown),
  🔧 tool calls with ↳ results, ⏳ background tasks. Bash calls show the full command (a heredoc only up to its
  opening line) and 3 lines of output; other tools show one line of each.
- Right, bottom: the message box. Each session keeps its own unsent draft: switch away and
  back, and what you typed for it is there again (for as long as the TUI runs).
  A sent message shows at once above the box as `⌨️ text ⏳`, until the transcript has it:
  a prompt typed into the tmux pane reaches the API several seconds after Enter, so the
  transcript is read again 0, 1, 2, 4 and 8 s after a send.
  While the box has the focus, nothing that comes in moves it or takes it away: it keeps its
  place, its width and its session, even one that is gone meanwhile (its row leaves the list
  once you leave the box), and notifications show over the list.
- Under the message box, always: `💻 willow · 🧠 opus-5-6 · ctx 89k/1M (9%) · 🔥 cached 42m · 🔌 claude remote control · 🔒 secure` =
  the host it runs or last ran on, model, context size, whether that context is [still cached](#prompt-cache-of-an-idle-session), the lane it is reached over
  (see [Lanes](#lanes)) and its [security level](#security-level). What is not known is left out, as the model of a Codex or ACP session.

### Prompt cache of an idle session

A message to a session whose prompt cache has expired writes its whole context to the cache again. For
an idle Claude Code session on Remote Control, the line under the message box says what yours will find:

- `🔥 cached 42m`: still cached, for 42 more minutes.
- `🧊 not cached, rewrites 238k`: expired. Consider a new session, unless you need that context.
- `📝 handed off, 20k summary`: Claude Code has replaced the context with a summary, so your message
  is cheap. What is written is the summary and the system prompt, about 45k in all.

🧊 and 📝 are also in the list, after the idle time. Claude Code hands off by itself about 55 min after the
last reply, before the 1 h cache expires, but only a context of 200k tokens or more (seen with 2.1.358; its setting is
`idleCompaction`), and not every time. The expiry is computed from the last reply and the cache lifetime in
its usage. It is an estimate: about 1 session in 10 shown as 🧊 is in fact still cached. Nothing is shown while a turn runs, nor on the other lanes.

### Security level

What confines a session, as the census found it on its host at most 5 min ago:

- `🔒 secure`, `🔒 super-secure`, `🔒 top-secret`: the whole session runs in nono, at that level of `nono-agent.py`.
  `🔒 bwrap` or `🔒 firejail`: in that sandbox.
- `🔒 codex workspace-write`, `🔒 claude-code`: only the commands it runs are confined, by the harness's own sandbox.
- `🔓 no-sandbox`: nothing confines it. No icon in the list.
- Nothing: not known, as before the first census is done, for an ACP agent, for a host the census does not reach, and with
  `--send-via api`.

## Keys

`y` allow (or answer a question) · `n` deny, with an optional reason for Claude ·
`s` start an archived session again ·
`↑/↓` pick · `m`/`Tab` type, `Enter` sends, `Ctrl+J` new line (the box wraps and grows),
`Ctrl+L` clears the box (`Ctrl+Z` undoes) · `Tab`/`Shift+Tab`/`Esc` back to list ·
`PageUp`/`PageDown` scroll the transcript, from the list and the message box alike (new
entries scroll into view only while you are at its end) · `i` interrupt ·
`e` rename · `x` end its Claude Code process, then archive (or restore in the archived view) · `a` toggle archived view ·
`o` open on claude.ai · `c` put a session that has only its tmux pane on Remote Control · `r` refresh · `q` quit ·
`F2` hide or show the bottom line, which lists the main keys that work where the focus is

`x` ends the process on its host (SIGTERM, then SIGKILL after 15 s) before it archives: archiving
alone only cuts the Remote Control link, and the process would go on working unseen. If the
process may still run (host down, or connected but not found), the session is not archived and
a message says why. To undo it: `a`, then `s` (start again).

Copy: drag the mouse over the transcript, `Ctrl+G` copies the selection (also in the message box) and says
`📋 copied N characters`. A line wrapped to the pane's width is copied as one line. It goes to the desktop clipboard (wl-copy, xclip or xsel, when
`$WAYLAND_DISPLAY` or `$DISPLAY` is set) and as OSC 52 to the terminal, which is what
reaches you when the TUI runs over ssh (under tmux needs `set -s set-clipboard on`; the
terminal must honour OSC 52 writes: kitty does by default, VTE terminals do not).

Links in Claude's text, `file://` ones included, are OSC 8 hyperlinks, which the terminal opens.
The TUI takes the mouse, so hold `Shift` (kitty: `Ctrl+Shift`) while clicking. Under tmux, the
outer terminal needs the feature: `set -as terminal-features ',*:hyperlinks'`. A `file://`
link of a session on another host names a file of that host.

## Stop hook

[`agentlanes/_ending.py`](agentlanes/_ending.py), the parser of end-of-turn questions, is also a
Claude Code Stop hook. It refuses, once per turn, an ending that asks something the parser
does not see (a question without an id), and tells the agent the form to use. It uses only the
standard library, so a host needs only that file. agent-fleet deploys a copy of it, `tools/question-check.py`, and
its tests name this path: after a change or a move here, hand the same to agent-fleet. `claude -p` and SDK runs are not checked. In
`~/.claude/settings.json`:

```json
{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "python3 /path/to/_ending.py", "timeout": 10}]}]}}
```

It cannot see a question written as a statement ("tell me which one you want"), and the agent
may still get the form wrong on its second try, which is let through.

## Permission prompts and questions

When the open session waits on a tool permission, a yellow bar shows it:
`✋ Bash: rm -rf build   y allow · n deny`. `y` allows; `n` asks for an optional reason
that Claude gets (an ACP agent does not). For an `AskUserQuestion` (`❓ asks:`) `y` opens the question: type an option
number (`1,3` when several are allowed) or your own answer. A prompt answered elsewhere
(terminal, phone) disappears on the next poll. A session that has only its tmux pane shows the
dialog of that pane instead, see [Screen](#screen).

## Sending messages

This is about Claude Code; the others are under [Other harnesses](#other-harnesses). The messages
you type go into the tmux pane that runs the session's Claude Code, as
if typed in its terminal (⌨️ in the transcript): typed as keystrokes, 100 characters per
burst, Ctrl+J between lines, then Enter, over `ssh <host>` when the pane is on another
machine. Not pasted: Claude Code shows a paste as `[Pasted text]` and sends it wrapped in
`<pasted_content>`. The session → pane map comes
from the fleet census (`~/bin/agents.py list --scope operator --json`: a card with both a
`claude-remote-control://session_…` and a `tmux://host/…?pane=…` interface), run at start,
every 5 min, and again before giving up on a session it did not map (a census with
errors, exit 3, still counts: its cards are good). A session with no
known pane gets nothing: the TUI says so and gives your text back to the box.
`--send-via api`, the default without a census program, posts messages on the phone's lane instead.

A host is reached under the name the census gives it when `~/.ssh/config` has that name,
else through its alias `<host>-<your login>`, else its only `<host>-*` alias, else by DNS:
the rule of the census itself. This holds for everything the TUI does over ssh.

A host that accepts no ssh from here is reached through agent-fleet's
`agent-bridge`: `~/bin/agent-bridge.py request HOST` shows the pane of a Claude Code session there and types into
it, with the same result as over ssh, and reads the transcript of a Codex or agentknit one, to which nothing can be sent. It applies to the hosts
of `bridge.hosts` in the [configuration file](#configuration-file) or, without a `[bridge]` there, to the `hosts` of
`~/bin/fleet.json` `agent_bridge` when this host is its `rendezvous`; the operator of that host first allows it with `agent-bridge.py trust`. Nothing else goes
through it: starting, ending or diagnosing a session there says `not reachable from HERE, only its panes are`.
A send whose answer is lost says `❔ not known if sent` and gives your text back: look before you send it again.

A slash command (`/compact`, `/cost`, a skill) runs because it is typed: Claude Code
shows it in the transcript as typed (`/simplify hello`), not the skill text it expands to;
it leaves the `⏳` line at once, since a local command (`/cost`, `/context`) never shows as
sent. A command that opens a dialog in the terminal (`/cost`, `/model`, `/config`) gets
it closed with Esc 2 s later, so your next message does not land in it; what the dialog
showed pops up in the TUI for 30 s. Esc goes only when the pane's last line is a dialog's
footer (`esc to close`, `cancel`, `go back`, `exit`), never on a running turn's
`esc to interrupt`. `/exit` (or `/quit`) in a session with background work (a shell, an agent) asks whether
to stop it, and Esc there means to stay: the TUI answers "Exit and stop tasks" and shows what stopped. At any other
question (keep the worktree?) it presses Esc and says that the session did not exit. A session without a tmux pane
(started by Harness Remote, say), or any with `--send-via api`, has its process ended on its host instead, as `x` does. `--send-via api` refuses slash commands: on that lane Claude Code hands them to the
model as plain text.

Interrupts and permission answers of a session on Remote Control always go over the API, with
`anthropic-client-platform: web_claude_ai` (`--platform` to change; also used by
`--send-via api`). Without it Claude Code takes them as coming from another Claude
session, not from you.

## Disconnected sessions

A session that no process connects to claude.ai is never listed, and is archived by itself
once its host confirms that no process runs it. The API's `connection_status` only says that
no Remote Control link is up, which a network loss also causes, so the TUI asks the host the
session ran on (found as for a start, below), at once and then every 5 minutes. A
notification names each session archived, and why:

- 💀 gone without a clean exit: the session file is left but its process is not (killed,
  crashed, or the host rebooted since).
- 🔄 the host rebooted after its last activity; ⏹ exited cleanly (no session file left).
- 🔑 its last words ask for `/login`, and no process runs it.
- its conversation now runs as another session (`--resume` may attach a new one).

Hidden but not archived, until that changes:

- 🟡 alive but disconnected: a Claude Code process still runs it there. Claude Code keeps
  `~/.claude*/sessions/<pid>.json` (`bridgeSessionId`, `procStart`) while it runs; the pid
  and its start time match a live process. A notification says so once, with Claude Code's
  own reason when its pane shows one (`Remote Control disconnected — OAuth token unavailable
  — run /login`); else the host either does not reach api.anthropic.com (network) or does
  (the link dropped, or Remote Control is off in that session: `/remote-control` in its pane).
- 🔑 the same, but Claude Code asks for `/login` (an OAuth token unavailable, a 401, or a
  `setup-token` token: Remote Control takes only a full login, `claude auth login`). The
  probe reads whether that config dir holds a full login now (token lengths only), and
  whether the process has `CLAUDE_CODE_OAUTH_TOKEN` in its environment (the name only): a
  login message left in the pane after a new login is 🟡, and a process started with a
  setup-token token stays 🔑 until it is restarted without it, since that variable wins.
- 🔌 the host does not answer over ssh (asleep, off or offline: a process there may be
  alive), or no host that answers has its transcript.
- the session you are typing to (⚪), until you leave the message box.

## Starting an archived session

`s` in the archived view (`a`) restores the session, then runs, on the host and in the directory where the session last ran,
`tmux new-session -d -s <title>-HHMM -c <cwd>` with `claude --resume <local id>
--remote-control <title> --dangerously-skip-permissions` in a login shell, with Claude
Code's session identity variables unset (agent-fleet `fleet.json` `claude_session_env`).
Claude Code may attach the resumed conversation to a new `cse_` session; the old one is then
archived again. A notification says how the start went (host, tmux session, or why not). It
is refused while a process still runs the conversation: that would be a second Claude Code on
it. A started session has 3 minutes to connect before it may be archived again.

It runs under the config dir holding the transcript (`CLAUDE_CONFIG_DIR`; for
`~/.claude`, set only where it holds a `.claude.json`): `--resume` finds a transcript only there. And only when that dir is logged
in as the account that owns the session (the `ownerAccountUuid` of the transcript's line
bound to that `cse_` id, against the dir's `.claude.json` `oauthAccount`): logged in as
another account, the resumed conversation would become that account's session. The TUI
then refuses and names both accounts; the conversation stays where it is until that dir
is logged in as its owner again.

The API keeps no host or directory for a session. The TUI takes them from the fleet
census cards while the session runs (host, cwd, transcript file) and keeps them in
`~/.local/state/ccremote-tui/origins.json`. A session it never saw running is searched
for on every census host and this one, in parallel (~30 s): the transcript
`~/.claude*/projects/*/*.jsonl` holding `"bridgeSessionId":"cse_…"` gives the config dir,
the local id (its file name) and the cwd (its first one). No match on any host: the TUI says so.

## Other harnesses

The live Codex and agentknit sessions of the fleet are listed among the Claude ones, all in one
order: those that need you (❓), then the latest activity first. The line above the transcript names their harness and directory (`codex · /home/m/watch`).
They come from the fleet census, like the session → pane map above, so they are not listed
with `--send-via api`. Each is reached over what its harness itself offers; what is read and
sent on each lane is in [PROTOCOL.md](PROTOCOL.md).

- Codex: the transcript is the session's rollout file; a message is queued with
  `codex queue --thread <id> --message <text> --resume` on the session's host, as the account
  that runs it (so only for your own sessions).
- agentknit: the transcript is the session's journal; a message is one `send` request on the
  session's control socket, which a session has only when it was started with
  `--control-socket`. A session without one is not listed. `/exit` (or `/quit`) ends the session,
  once its turn is over if one runs; the messages still queued there do not run. An `agentknit-tui`
  too old to act on that stays, and you are told so.

On the sessions of these two lanes the transcript is the last 256 KiB of the file, shown whole, and only
`m` (type a message) and `Enter` (send) act. The other keys are refused with a message:
interrupt, rename, archive, start again, open on claude.ai, and the answers to permission
prompts and questions. A message that cannot be sent is given back to the message box, with
the reason. A session leaves the list when the census no longer lists it.

A census takes about 30 s. Until the first one is done, the list shows the Codex and agentknit
sessions of the last census of an earlier start (`~/.local/state/ccremote-tui/census.json`),
marked 💤: one of them may have ended since, so nothing can be sent to them yet.

### ACP agents, through Harness Remote

The agents that a [Harness Remote](https://github.com/giuliastro/harness-remote) daemon runs are
listed too (`🔌 acp`): those of `acp.url` in the [configuration
file](#configuration-file), `--acp URL` for another daemon, `--acp ""` for none. Its password is read from the
keyring (for `https://harness.example.org`, service `harness-remote-harness`, user `harness`), where `remote-agent login` puts it. `i` interrupts,
`y` and `n` answer permission prompts, `e` renames (not agentknit). The first message to one waits
for the first census, about 30 s: until then another process may be running the session.

`/exit` (or `/quit`) leaves a session of this lane: it stops the turn, if one runs, and takes the
session off the list until something uses it again. The conversation is kept, and
`remote-agent AGENT/ID` goes on with it. The agent's process is not ended at once: the daemon closes that of an idle
Claude session after 30 min. Other slash commands go to the agent as they are.

The daemon knows every session its agents have on disk. Listed are those at work or waiting for
you, and those used in the last 24 h, unless another lane serves them: a Claude session on Remote
Control keeps its one row there. Highlighting a Claude session of this lane makes the daemon load
it, which starts a Claude Code process on its host; when that process connects to Remote Control,
the next census moves the session to that lane.

## Development

```
uv venv && uv pip install -e '.[dev]'          # pulls ../claude-remote-control editable
pytest -q --cov=agentlanes --cov=ccrtui        # against ccremote.testing.FakeServer, no network
ruff check . && mypy agentlanes ccrtui tests
```

Two packages, and imports go one way only (`tests/test_layers.py` checks it):

- `agentlanes`, the library: lists the agents of the fleet and reaches each over its lane. It has no
  thread, no timer and no user interface, and imports neither `ccrtui` nor Textual nor Rich.
- `ccrtui`, the TUI on top of it: what is shown and when to ask again. It uses only the names
  that `agentlanes` exports.

```python
import httpx
from agentlanes import Fleet, connect, discover, from_file

fleet = Fleet()
agents = connect(httpx.Client(timeout=20), from_file(None), fleet=fleet, panes=fleet.census,
                 accounts=lambda known: discover(fleet.hosts, fleet.run, fleet.here, known))
agents.census()  # about 30 s; raises NoCensus without ~/bin/agents.py: then leave out panes= and this line
agents.discover()  # every account; without it, only this host's default one
agents.refresh()
agents.refresh_activity()
for r in agents.rows():
    print(r.state, r.harness, r.host, r.title)
    print(agents.read(r.id).last_text)  # what it said last, or its pane's screen
```

Every session is reached over a `Lane` (`_base.py`; what each serves is under [Lanes](#lanes)), and `Agents` knows no lane in particular:

| Lane | Sessions | Besides listing, reading and sending |
|---|---|---|
| `ClaudeLane` | Claude Code on Remote Control, over claude.ai | interrupt, answer prompts, rename, archive, start again, open |
| `PaneLane` | Claude Code not on Remote Control, in its tmux pane | interrupt, answer prompts, put on Remote Control (`attach`) |
| `CodexLane` | Codex | |
| `AgentknitLane` | agentknit | |
| `AcpLane` | The agents of a [Harness Remote](https://github.com/giuliastro/harness-remote) daemon: agentknit, Claude Code… | interrupt, answer prompts, rename (not agentknit) |

To add one: subclass `FileLane` (`_lanes.py`) when the census lists the sessions and each writes its
transcript to a file: `_targets`, `_entries` and `send`. Else subclass `Lane`: `has`, `rows`,
`feed`, `read` and `send`. Name in `can` the other operations it overrides; set `name` if its
harness has another lane. Then add it in `lanes()` or `connect()` (`_connect.py`) and to the cases of `tests/test_agents.py`. The TUI does not change.

In `agentlanes`: `_connect.py` makes an `Agents` (`_agents.py`), the entry point, over every lane;
`_base.py` says what a lane is; `_claude.py` and `_pane.py` are the two lanes to Claude Code;
`_model.py` turns API JSON into rows and transcript entries (pure);
`_lanes.py` has the lanes to Codex and agentknit, `_acp.py` the one to Harness Remote;
`_tmux.py` maps sessions to tmux panes and types into them;
`_unattached.py` finds the Claude sessions not on Remote Control, and runs the look at a pane;
`_hosts.py` runs a command on a fleet host, `_ssh.py` picks the name ssh gets for it;
`_config.py` reads the configuration file;
`_bridge.py` asks agent-bridge for the panes and transcripts of a host without ssh access;
`_accounts.py` finds the accounts Claude Code is logged in as, with credentials;
`_quota.py` reads their quotas;
`_restart.py` runs the census, finds where an archived session ran and starts it there;
`_diagnose.py` asks a host what became of a session, `_terminate.py` ends its process;
`_ending.py` parses end-of-turn questions.

In `ccrtui`: `_app.py` is the Textual app, `_format.py` and `_quota.py` write what it shows,
`_unwrap.py` undoes line wrapping in what you copy, `_cli.py` is the command line. `_accounts.py` and
`_restart.py` only keep the old names of library modules for scripts that import them.
