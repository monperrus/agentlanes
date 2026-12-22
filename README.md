# ccremote-tui

Terminal UI over your Claude Code **Remote Control** sessions (the ones you see in
the Claude app / claude.ai/code): list them, read their transcripts live, send
messages, interrupt, rename, archive. Built on
[`ccremote`](../claude-remote-control) (unofficial, reverse-engineered API).

```
uv venv && uv pip install -e '.[dev]'     # pulls ../claude-remote-control editable
ccremote-tui [--interval 5] [--history 100] [--credentials PATH] [--send-via tmux|api]
```

Needs the claude.ai logins of Claude Code (`.credentials.json`, with its trusted-device
token: transcripts, interrupts, answers and archiving require it); see Accounts.

## Accounts

An account sees only its own Remote Control sessions, so the TUI lists every account
Claude Code is logged in as: each config dir (`~/.claude`, or any `~/.claude*` used as
`CLAUDE_CONFIG_DIR`) holding a `.credentials.json`, with its account in `.claude.json`
`oauthAccount` (`~/.claude.json` for `~/.claude`). This host's dirs come first (`~/.claude`
before the others), then the census hosts', over ssh; one account is used through the
first dir found. Accounts are found again after each census, which may know new hosts;
an account stays while its host misses the census or does not answer, and goes once
its host answers without it (logged out).
`--send-via api` runs no census: only this host's accounts.

A remote account's credentials are read over ssh, kept in memory and read again 5 min
before their `expiresAt`. The TUI never refreshes a token (that would rotate the refresh
token and log that Claude Code out): an account whose host runs no Claude Code lets its
token expire, and the TUI says once that its listing fails. `--credentials PATH` lists
only that file's account.

## Screen

- Left: Remote Control sessions, the latest end of turn first, reordered at each poll
  (`external_metadata.turn.ended_at`; the last event for a session the API gives none).
  The first column is one icon. A session connected to claude.ai (a Claude Code process
  runs it) shows its state: ✋ permission, ❓ blocked, ❌ failed, ⏳ waiting on something it started (CI, a
  wake, a job), ⚙️ running, ✅ done, ❔ a state this TUI does not know. The state comes from Claude
  Code's end-of-turn classifier, which files a turn that asks you something but also says
  it will re-check on its own as waiting: a ⏳ session whose last message has a
  question id (`Q4.1`) after "Need from you", or whose summary has one, shows as ❓.
  A session with no process connected shows why, as its host says (see "Why a session
  is ⚪"): 🔑 login required, 🟡 alive but disconnected, 💀 killed or crashed, 🔄 host
  rebooted, ⏹ exited, 🔌 host unreachable, ⚪ until its host has answered (asked again
  every 5 minutes). 📦 = archived. The third column says whose and where: `hazelbra@willow` = the account
  (its email's local part, shown with several accounts) and the host the session runs or
  last ran on (known from the census). `age` = since created, `idle` = since its last event.
  Live sessions that are not on Remote Control come first (the census finds them; claude.ai
  and the phone do not show them): the right side is then their tmux screen. When it asks
  something (✋), `y` picks option 1 if that is Yes, `n` presses Esc, and sending a number
  picks that option; nothing is pressed if the pane shows another prompt by then. Messages
  are typed into the pane, `/remote-control` too, which attaches the session. Archive, rename
  and open need Remote Control. Not listed with `--send-via api`, which runs no census.
- Right, top: the highlighted session's state, account (with several) and its
  `post_turn_summary`.
- Right, below: its transcript, polled every `--interval` s: 📱 you (any client), 🔀 messages from
  other sessions, ⌨️ prompts typed in the terminal, Claude's text as Markdown,
  💭 its thinking where readable (progress notes, or summaries when the session's Claude Code
  has `"showThinkingSummaries": true` in its `settings.json`; the rest is encrypted, not shown),
  🔧 tool calls with ↳ results, ⏳ background tasks. Bash calls show the full command (a heredoc only up to its
  opening line) and 3 lines of output; other tools show one line of each.
  A ⚪ (not archived) session shows no transcript and no message box, but why it is not
  connected (see below) and a `▶ Start again` button; once it is connected again, its
  transcript comes back.
- Right, bottom: the message box. Each session keeps its own unsent draft: switch away and
  back, and what you typed for it is there again (for as long as the TUI runs).
  A sent message shows at once above the box as `⌨️ text ⏳`, until the transcript has it:
  a prompt typed into the tmux pane reaches the API several seconds after Enter, so the
  transcript is read again 0, 1, 2, 4 and 8 s after a send.
- Under the message box, always: `🧠 opus-5-6 · CC 2.1.354 · ctx 89k/1M (9%)` = model, Claude
  Code version and context size, from the session list (last known values for a ⚪ session).

## Keys

`y` allow (or answer a question) · `n` deny, with an optional reason for Claude ·
`s` start a stopped session again (or `Tab`, `Enter` on the button) ·
`↑/↓` pick · `m`/`Tab` type, `Enter` sends, `Ctrl+J` new line (the box wraps and grows) · `Tab`/`Shift+Tab`/`Esc` back to list ·
`PageUp`/`PageDown` scroll the transcript, from the list and the message box alike (new
entries scroll into view only while you are at its end) · `i` interrupt ·
`e` rename · `x` end its Claude Code process, then archive (or restore in the archived view) · `a` toggle archived view ·
`o` open on claude.ai · `r` refresh · `q` quit

`x` ends the process on its host (SIGTERM, then SIGKILL after 15 s) before it archives: archiving
alone only cuts the Remote Control link, and the process would go on working unseen. If the
process may still run (host down, or connected but not found), the session is not archived and
a message says why. To undo it: `a`, `x` (restore), then `s` (start again).

Copy: drag the mouse over the transcript, `Ctrl+C` copies the selection and says
`📋 copied N characters`. It goes to the desktop clipboard (wl-copy, xclip or xsel, when
`$WAYLAND_DISPLAY` or `$DISPLAY` is set) and as OSC 52 to the terminal, which is what
reaches you when the TUI runs over ssh (under tmux needs `set -s set-clipboard on`; the
terminal must honour OSC 52 writes: kitty does by default, VTE terminals do not).

## Permission prompts and questions

When the open session waits on a tool permission, a yellow bar shows it:
`✋ Bash: rm -rf build   y allow · n deny`. `y` allows; `n` asks for an optional reason
that Claude gets. For an `AskUserQuestion` (❓) `y` opens the question: type an option
number (`1,3` when several are allowed) or your own answer. A prompt answered elsewhere
(terminal, phone) disappears on the next poll.

## Sending messages

The messages you type go into the tmux pane that runs the session's Claude Code, as
if typed in its terminal (⌨️ in the transcript): typed as keystrokes, 100 characters per
burst, Ctrl+J between lines, then Enter, over `ssh <host>` when the pane is on another
machine. Not pasted: Claude Code shows a paste as `[Pasted text]` and sends it wrapped in
`<pasted_content>`. The session → pane map comes
from the fleet census (`~/bin/agents.py list --scope operator --json`: a card with both a
`claude-remote-control://session_…` and a `tmux://host/…?pane=…` interface), run at start,
every 5 min, and again before giving up on a session it did not map (a census with
errors, exit 3, still counts: its cards are good). A session with no
known pane gets nothing: the TUI says so and gives your text back to the box.
`--send-via api` posts messages on the phone's lane instead.

A slash command (`/compact`, `/cost`, a skill) runs because it is typed: Claude Code
shows it in the transcript as typed (`/simplify hello`), not the skill text it expands to;
it leaves the `⏳` line at once, since a local command (`/cost`, `/context`) never shows as
sent. A command that opens a dialog in the terminal (`/cost`, `/model`, `/config`) gets
it closed with Esc 2 s later, so your next message does not land in it; what the dialog
showed pops up in the TUI for 30 s. Esc goes only when the pane's last line is a dialog's
footer (`esc to close`, `cancel`, `go back`, `exit`), never on a running turn's
`esc to interrupt`. `--send-via api` refuses slash commands: on that lane Claude Code hands them to the
model as plain text.

Interrupts and permission answers always go over the API, with
`anthropic-client-platform: web_claude_ai` (`--platform` to change; also used by
`--send-via api`). Without it Claude Code takes them as coming from another Claude
session, not from you.

## Why a session is ⚪

The API's `connection_status` only says that no Remote Control link is up. For each such
session the TUI asks the host it ran on (found as for a start, below), every 5 minutes
(every minute while its panel shows), and shows the answer as its icon and in its panel:

- 🔑 login required: Claude Code's own words, in its pane or as the transcript's last
  entry, ask for `/login` (an OAuth token unavailable, a 401, or a `setup-token` token:
  Remote Control takes only a full login, `claude auth login`). Alive or not, nothing
  reconnects until that host's config dir is logged in again.
  The probe also reads whether that config dir holds a full login now (token lengths
  only), and whether the process has `CLAUDE_CODE_OAUTH_TOKEN` in its environment (the
  name only): a login message left in the pane after a new login is 🟡 (`/remote-control`
  in the pane), and a process started with a setup-token token stays 🔑 until it is
  restarted without it, since that variable wins over the login.
- 🟡 alive but disconnected: a Claude Code process still runs it there. Claude Code keeps
  `~/.claude*/sessions/<pid>.json` (`bridgeSessionId`, `procStart`) while it runs; the pid
  and its start time match a live process. Claude Code's own reason leads when its pane
  shows one (`Remote Control disconnected — OAuth token unavailable — run /login`); else
  the host either does not reach
  api.anthropic.com (network) or does (the link dropped, or Remote Control is off in that
  session: `/remote-control` in its pane). Start is refused: it would be a second Claude
  Code on the same conversation.
- 💀 gone without a clean exit: the session file is left but its process is not (killed,
  crashed, or the host rebooted since).
- 🔄 the host rebooted after its last activity; ⏹ exited cleanly (no session file left).
- 🔌 the host does not answer over ssh: asleep, off or offline; a process there may be alive.

Each comes with the transcript's last entry and last API error, and the last lines of its
tmux pane when the pane is still there.

## Starting a stopped session

`s` (or the button) runs, on the host and in the directory where the session last ran,
`tmux new-session -d -s <title>-HHMM -c <cwd>` with `claude --resume <local id>
--remote-control <title> --dangerously-skip-permissions` in a login shell, with Claude
Code's session identity variables unset (agent-fleet `fleet.json` `claude_session_env`).
Claude Code may attach the resumed conversation to a new `cse_` session (a new row) and
leave the stopped row as it is; its panel keeps how the start went (host, tmux session,
or why not).

It runs under the config dir holding the transcript (`CLAUDE_CONFIG_DIR`, unset for
`~/.claude`): `--resume` finds a transcript only there. And only when that dir is logged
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

## Development

```
pytest -q --cov=ccrtui        # against ccremote.testing.FakeServer, no network
ruff check . && mypy ccrtui
```

`ccrtui/_model.py` turns API JSON into rows and transcript entries (pure);
`ccrtui/_tmux.py` maps sessions to tmux panes and types into them;
`ccrtui/_accounts.py` finds the accounts Claude Code is logged in as, with credentials;
`ccrtui/_restart.py` finds where a stopped session ran and starts it there;
`ccrtui/_app.py` is the Textual app; `ccrtui/_cli.py` the entry point.
