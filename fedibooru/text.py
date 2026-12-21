"""Cleaning up and showing the plain text people write. There's no markup, except that addresses and >>12 become links."""

from __future__ import annotations

import html
import re
from urllib.parse import quote
import unicodedata
from html.parser import HTMLParser

DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:\d{1,5})?$")
_LINK = re.compile(r"https?://[^\s<>\"']+|>>(\d{1,12})\b|\[\[([^\[\]\n]{1,100})\]\]")


def _visible(ch: str) -> bool:
    # Cc: control characters, Cs: halves of characters. The others turn the direction of the text around them.
    return unicodedata.category(ch) not in ("Cc", "Cs") and ch not in "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\ufeff"


def clean_line(value: str, most: int) -> str:
    value = "".join(ch if _visible(ch) else " " for ch in value or "")
    return " ".join(value.split())[:most].strip()


def clean_text(value: str, most: int) -> str:
    lines = (value or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out = "\n".join("".join(ch for ch in line if _visible(ch) or ch == "\t").rstrip() for line in lines)
    return re.sub(r"\n{3,}", "\n\n", out).strip()[:most].strip()


def clean_url(value: str) -> str:
    """A web address, or "" if it isn't one."""
    value = clean_line(value, 1000)
    return value if re.fullmatch(r"https?://[^\s/]+\S*", value, re.I) else ""


def to_html(value: str, booru_path: str = "") -> str:
    """Plain text as paragraphs. `booru_path`: where >>12 leads."""
    def link(m: re.Match) -> str:
        if m[2] is not None:                             # [[a tag]]: its wiki page
            name = re.sub(r"\s+", "_", m[2].strip().lower())
            if not booru_path or not name:
                return html.escape(m[0])
            return f'<a href="{html.escape(booru_path)}/wiki/{quote(name)}">{html.escape(m[2].strip())}</a>'
        if m[1]:
            return f'<a href="{html.escape(booru_path)}/{m[1]}">&gt;&gt;{m[1]}</a>' if booru_path else html.escape(m[0])
        url = m[0].rstrip(".,;:!?)")
        return (f'<a href="{html.escape(url)}" rel="nofollow ugc noopener">{html.escape(url)}</a>'
                + html.escape(m[0][len(url):]))

    def line(s: str) -> str:
        out, at = "", 0
        for m in _LINK.finditer(s):
            out += html.escape(s[at:m.start()]) + link(m)
            at = m.end()
        return out + html.escape(s[at:])
    return "".join("<p>" + "<br>".join(line(x) for x in p.split("\n")) + "</p>" for p in value.split("\n\n") if p.strip())


class _Plain(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag == "br":
            self.out.append("\n")
        elif tag in ("p", "div", "li", "blockquote") and self.out:
            self.out.append("\n\n" if tag == "p" else "\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def from_html(value: str, most: int) -> str:
    """What other software sends, as plain text."""
    parser = _Plain()
    parser.feed((value or "")[:200_000])
    parser.close()
    return clean_text("".join(parser.out), most)
