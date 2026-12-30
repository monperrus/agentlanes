"""Links in Claude's text reach the terminal as OSC 8 hyperlinks, those to files too."""

from __future__ import annotations

import pytest
from rich.console import Console
from textual.app import App, ComposeResult

from agentlanes import Entry
from ccrtui._app import Transcript, render_entry


class Log(App[None]):
    def compose(self) -> ComposeResult:
        yield Transcript()


async def shown(text: str) -> str:
    """What the transcript sends to the terminal for *text* of Claude's."""
    app = Log()
    async with app.run_test(size=(200, 10)) as pilot:
        log = app.query_one(Transcript)
        log.write(render_entry(Entry("assistant", text)))
        await pilot.pause()
        console = Console(force_terminal=True, color_system="truecolor")
        return "".join(log.render_line(y).render(console) for y in range(3))


@pytest.mark.parametrize("url", [
    "file:///home/me/results/evasion-v2.md", "FILE:///a%20b.md", "https://example.org/a"])
async def test_a_link_is_a_hyperlink(url: str) -> None:
    out = await shown(f"see [results/v2.md]({url}).")
    assert f";{url}\x1b\\" in out
    assert "results/v2.md" in out and "](" not in out


async def test_a_script_is_no_link() -> None:
    assert "\x1b]8;" not in await shown("[x](javascript:alert(1))")
