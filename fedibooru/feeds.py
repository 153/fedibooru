"""Atom feeds of the newest posts: a booru's, every booru's, or a search's. Feed readers don't log in, so they get what
a visitor sees: safe posts only."""

from __future__ import annotations

from urllib.parse import quote
from xml.etree.ElementTree import Element, SubElement, tostring

from markupsafe import escape
from sqlalchemy.orm import Session

from . import search, tags, urls
from .config import settings
from .models import Booru

SIZE = 30


def atom(db: Session, booru: Booru | None, q: str) -> bytes:
    found, _ = search.find(db, q, booru, None, 1, SIZE)
    where = booru.title if booru else settings.name
    title = f"{q} - {where}" if q.strip() else where
    page = urls.base() + (booru.catalog if booru else "/posts") + (f"?q={quote(q)}" if q.strip() else "")
    feed = Element("feed", xmlns="http://www.w3.org/2005/Atom")
    SubElement(feed, "title").text = title
    SubElement(feed, "id").text = page
    SubElement(feed, "link", href=page, rel="alternate", type="text/html")
    newest = found[0].published_at if found else (booru.created_at if booru else None)
    SubElement(feed, "updated").text = _when(newest) if newest else "1970-01-01T00:00:00Z"
    SubElement(feed, "generator").text = "Fedibooru"
    for post in found:
        link = urls.base() + post.path if post.booru.local else post.ap_id
        entry = SubElement(feed, "entry")
        SubElement(entry, "title").text = f"Post {post.number}" + ("" if booru else f" in {post.booru.title}")
        SubElement(entry, "id").text = post.ap_id
        SubElement(entry, "link", href=link, rel="alternate", type="text/html")
        SubElement(entry, "published").text = _when(post.published_at)
        SubElement(entry, "updated").text = _when(post.updated_at or post.published_at)
        if post.uploader is not None and not post.uploader.deleted:
            SubElement(SubElement(entry, "author"), "name").text = post.uploader.username
        names = tags.names_of(db, post)
        for name in names:
            SubElement(entry, "category", term=name)
        thumb = post.thumb_src if post.thumb_src.startswith("http") else urls.base() + post.thumb_src
        html = (f'<p><a href="{escape(link)}"><img src="{escape(thumb)}" alt="Post {post.number}"></a></p>'
                f"<p>{escape(' '.join(names))}</p>")
        SubElement(entry, "content", type="html").text = html
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + tostring(feed, encoding="unicode").encode()


def _when(dt) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
