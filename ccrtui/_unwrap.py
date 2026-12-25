"""Which line breaks of a rendered entry come from wrapping it to the pane's width. Rich does
not record them, so the entry is rendered again, too wide to wrap, and compared."""

from __future__ import annotations

import re

from rich.console import Console, RenderableType
from rich.markdown import Markdown
from rich.segment import Segment
from rich.text import Text

MAX_WIDTH = 10_000  # code blocks are padded to the width: bounds the memory of a render


def _unwrapped(content: RenderableType, console: Console) -> list[str]:
    source = content.markup if isinstance(content, Markdown) else str(content)
    paragraphs = re.split(r"\n\s*\n", source.expandtabs())
    width = min(2 * max(map(len, paragraphs)) + 100, MAX_WIDTH)  # 2: a wide character's cells
    options = console.options.update(width=width, height=None)
    lines = Segment.split_lines(console.render(content, options))
    return ["".join(segment.text for segment in line).strip() for line in lines]


def _split_over(line: str, rows: list[str]) -> list[str] | None:
    """The text dropped at each break when the first of *rows* are *line* wrapped (empty
    list: the first row is the whole line); None when they are not."""
    gaps: list[str] = []
    rest = line
    for i, row in enumerate(rows):
        text = rest.lstrip() if i else rest
        if not text.startswith(row) or (rest and not row):
            return None
        if i:
            gaps.append(rest[:len(rest) - len(text)])
        rest = text[len(row):]
        if not rest.strip():
            return gaps
    return None


def soft_breaks(rows: list[str], content: RenderableType, console: Console) -> dict[int, str]:
    """For each of *rows* (*content* as wrapped on screen) that continues the row above: its
    index, and the text the break replaced ("" inside a word). A row that matches no
    unwrapped line, as in a table, is taken as a line of its own."""
    if not isinstance(content, Markdown | Text):
        return {}
    rows = [row.strip() for row in rows]
    lines = _unwrapped(content, console)
    breaks: dict[int, str] = {}
    y = at = 0
    while y < len(rows):
        for n in range(at, len(lines)):
            gaps = _split_over(lines[n], rows[y:]) if rows[y] or not lines[n] else None
            if gaps is not None:
                breaks.update({y + 1 + i: gap for i, gap in enumerate(gaps)})
                y += len(gaps)
                at = n + 1
                break
        y += 1
    return breaks
