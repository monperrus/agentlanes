# ccremote-tui

Terminal UI over your Claude Code **Remote Control** sessions (the ones you see in
the Claude app / claude.ai/code): list them, read their transcripts live, send
messages, interrupt, rename, archive. Built on
[`ccremote`](../claude-remote-control) (unofficial, reverse-engineered API).

```
uv venv && uv pip install -e '.[dev]'     # pulls ../claude-remote-control editable
ccremote-tui [--interval 5] [--history 100] [--credentials PATH]
```

Needs the claude.ai login of Claude Code (`~/.claude/.credentials.json`, with its
trusted-device token: transcripts, sending and archiving require it).

## Screen

- Left: Remote Control sessions, the ones waiting for you first (✋ permission, ❓ blocked,
  ❌ failed, ⏳ waiting on something it started (CI, a wake, a job), ⚙️ running, ✅ done,
  ❔ a state this TUI does not know), then most recent. The state comes from Claude
  Code's end-of-turn classifier, which files a turn that asks you something but also says
  it will re-check on its own as waiting: a ⏳ session whose last message has a
  question id (`Q4.1`) after "Need from you", or whose summary has one, shows as ❓.
  🟢 = a Claude Code process is attached, ⚪ = none (messages queue until one attaches),
  📦 = archived. `age` = since created,
  `idle` = since its last event.
- Right, top: the highlighted session's state, context window used and its `post_turn_summary`.
- Right, below: its transcript, polled every `--interval` s: 📱 you (any client), 🔀 messages from
  other sessions, ⌨️ prompts typed in the terminal, Claude's text as Markdown,
  🔧 tool calls with ↳ results, ⏳ background tasks. Bash calls show the full command (a heredoc only up to its
  opening line) and 3 lines of output; other tools show one line of each.

## Keys

`y` allow (or answer a question) · `n` deny, with an optional reason for Claude ·
`↑/↓` pick · `m`/`Tab` type, `Enter` sends, `Ctrl+J` new line (the box wraps and grows) · `Tab`/`Shift+Tab`/`Esc` back to list · `i` interrupt ·
`e` rename · `x` archive (or restore in the archived view) · `a` toggle archived view ·
`o` open on claude.ai · `r` refresh · `q` quit

Copy: drag the mouse over the transcript, `Ctrl+C` copies the selection (OSC 52: under tmux
needs `set -s set-clipboard on`).

## Permission prompts and questions

When the open session waits on a tool permission, a yellow bar shows it:
`✋ Bash: rm -rf build   y allow · n deny`. `y` allows; `n` asks for an optional reason
that Claude gets. For an `AskUserQuestion` (❓) `y` opens the question: type an option
number (`1,3` when several are allowed) or your own answer. A prompt answered elsewhere
(terminal, phone) disappears on the next poll.

Messages, interrupts and answers are sent with `anthropic-client-platform: web_claude_ai`
(`--platform` to change). Without it Claude Code takes them as coming from another Claude
session, not from you.

## Development

```
pytest -q --cov=ccrtui        # against ccremote.testing.FakeServer, no network
ruff check . && mypy ccrtui
```

`ccrtui/_model.py` turns API JSON into rows and transcript entries (pure);
`ccrtui/_app.py` is the Textual app; `ccrtui/_cli.py` the entry point.
