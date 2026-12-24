"""Visible text of an HTML document, read with the standard parser instead of regular expressions."""

from __future__ import annotations

from html.parser import HTMLParser

# Elements whose content is never shown to a reader.
HIDDEN_ELEMENTS = frozenset({"script", "style", "noscript"})
# Elements whose end tag ends a line of text.
BLOCK_ELEMENTS = frozenset({"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr"})
LINE_BREAK = "br"


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []
        self._hidden_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in HIDDEN_ELEMENTS:
            self._hidden_depth += 1
        elif tag == LINE_BREAK:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in HIDDEN_ELEMENTS:
            self._hidden_depth = max(self._hidden_depth - 1, 0)
        elif tag in BLOCK_ELEMENTS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._hidden_depth:
            self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts).strip()


def html_to_text(html: str) -> str:
    """Text a reader would see: tags removed, entities decoded, scripts and styles dropped.

    Block elements end a line. Tag names are matched the way a browser matches them, so `<SCRIPT >`
    and `</script >` hide their content like the plain spelling; an element that is never closed
    hides everything after it.
    """
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    return parser.text()


def html_to_line(html: str) -> str:
    """`html_to_text` with every run of whitespace collapsed to one space."""
    return " ".join(html_to_text(html).split())
