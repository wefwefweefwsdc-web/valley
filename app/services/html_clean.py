"""Allow-list cleaning for question HTML written by staff or a chatbot.

The cleaned text holds only the tags below, no attributes but a table cell's span, and
escaped text. The browser then reads exactly what we wrote: no script, no event
handler, no link or picture can come through a question.
"""

from html import escape
from html.parser import HTMLParser

ALLOWED_TAGS = frozenset(
    {
        "p",
        "br",
        "hr",
        "b",
        "strong",
        "i",
        "em",
        "u",
        "s",
        "sub",
        "sup",
        "span",
        "div",
        "blockquote",
        "code",
        "pre",
        "h3",
        "h4",
        "ul",
        "ol",
        "li",
        "table",
        "caption",
        "thead",
        "tbody",
        "tfoot",
        "tr",
        "th",
        "td",
    }
)
_VOID_TAGS = frozenset({"br", "hr"})
_SPAN_ATTRS = frozenset({"colspan", "rowspan"})
# Their contents are code, not words: dropped with the tag
_DROPPED_WITH_CONTENTS = frozenset({"script", "style"})


class _Cleaner(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.open: list[str] = []
        self.skipping = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _DROPPED_WITH_CONTENTS:
            self.skipping += 1
            return
        if self.skipping or tag not in ALLOWED_TAGS:
            return
        kept = ""
        if tag in ("td", "th"):
            for name, value in attrs:
                if name in _SPAN_ATTRS and value and value.isdigit() and int(value) <= 100:
                    kept += f' {name}="{int(value)}"'
        self.out.append(f"<{tag}{kept}>")
        if tag not in _VOID_TAGS:
            self.open.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _DROPPED_WITH_CONTENTS:
            self.handle_endtag(tag)
        else:
            self.skipping = max(0, self.skipping - 1)

    def handle_endtag(self, tag: str) -> None:
        if tag in _DROPPED_WITH_CONTENTS:
            self.skipping = max(0, self.skipping - 1)
            return
        if self.skipping or tag in _VOID_TAGS or tag not in self.open:
            return
        while self.open:
            last = self.open.pop()
            self.out.append(f"</{last}>")
            if last == tag:
                break

    def handle_data(self, data: str) -> None:
        if not self.skipping:
            self.out.append(escape(data, quote=False))

    def result(self) -> str:
        self.close()
        return "".join(self.out) + "".join(f"</{tag}>" for tag in reversed(self.open))


def clean_html(text: str) -> str:
    """The allowed part of an HTML fragment. Comments, doctype and unknown tags are
    dropped; their text is kept, escaped."""
    cleaner = _Cleaner()
    cleaner.feed(text)
    return cleaner.result()
