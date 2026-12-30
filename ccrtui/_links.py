"""Claude's text as Markdown, whose links to local files are links too: the parser that Rich
uses takes `file:` for unsafe, as in a web page, and leaves `[a.md](file:///a.md)` as is."""

from __future__ import annotations

from markdown_it import MarkdownIt
from rich.markdown import Markdown


class _Parser(MarkdownIt):
    def validateLink(self, url: str) -> bool:
        return url.strip().lower().startswith("file:") or super().validateLink(url)


class LinkedMarkdown(Markdown):
    def __init__(self, markup: str) -> None:
        super().__init__(markup)
        self.parsed = _Parser().enable("strikethrough").enable("table").parse(markup)
