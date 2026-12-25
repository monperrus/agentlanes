"""Line breaks from wrapping are told from those of the text."""

from __future__ import annotations

import pytest
from rich.console import Console, RenderableType
from rich.markdown import Markdown
from rich.segment import Segment
from rich.text import Text

from ccrtui._unwrap import soft_breaks


def wrapped(content: RenderableType, width: int) -> tuple[list[str], dict[int, str]]:
    console = Console(width=width)
    rows = ["".join(s.text for s in line)
            for line in Segment.split_lines(console.render(content))]
    return rows, soft_breaks(rows, content, console)


@pytest.mark.parametrize(("content", "width", "breaks"), [
    (Text("aaaa bbbb"), 4, {1: " "}),
    (Text("aaaa bbbb"), 9, {}),  # fits exactly
    (Text("aaaa\nbbbb"), 4, {}),  # its own line break
    (Text("aaaabbbb"), 4, {1: ""}),  # inside a word
    (Text("aaaa\n\nbbbb cccc"), 4, {3: " "}),
    (Text(""), 4, {}),
    (Text("日本日本"), 4, {1: ""}),
])
def test_breaks(content: Text, width: int, breaks: dict[int, str]) -> None:
    assert wrapped(content, width)[1] == breaks


def test_table_rows_stay_apart_and_text_after_it_is_joined() -> None:
    table = "| a | b |\n|---|---|\n| one two three four | x |\n\n"
    rows, breaks = wrapped(Markdown(table + "after the table comes text"), 16)
    after = next(i for i, row in enumerate(rows) if row.startswith("after"))
    assert min(breaks) == after + 1 and set(breaks.values()) == {" "}
