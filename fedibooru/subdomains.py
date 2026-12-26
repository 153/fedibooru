"""Boorus at their own subdomain: giko.example.com/794 shows what example.com/b/giko/794 does.

That's where browsers are sent, and where links lead. Inside, and to other servers, a booru stays at /b/giko: its ids
don't change, and software that asks a subdomain is sent there. This wraps the whole app, which doesn't know about it: the short address
of a request is made the long one, and in the answer, links to this booru are made short and links to the rest of the
site lead to the main address.

It needs a wildcard DNS record and certificate, so it's off unless `subdomains` is set: see README.md.
"""

from __future__ import annotations

import re
from typing import Iterable
from urllib.parse import quote, unquote

from .config import settings
from .security import valid_name

HOME = {"www"}                                             # not a booru: the site itself
# No new booru can have these names: they're commonly other things at a domain, or look like it
RESERVED = HOME | {"account", "accounts", "api", "autoconfig", "autodiscover", "cdn", "ftp", "imap", "login", "mail", "ns1", "ns2",
                   "pop", "secure", "smtp", "static", "status", "webmail"}
# Files and such that every address serves itself, so that pages need nothing from another one
SHARED = ("/static/", "/file/", "/thumb/", "/logo/", "/counter/", "/accent/", "/api/", "/captcha.png")
# What forms on a booru's pages send that isn't at the booru's own address. It's done in place, to stay on the subdomain
FORMS = ("/logout", "/theme", "/comments/")
LINK = re.compile(r'\b(href|src|action)="(/(?!/)[^"]*)"')    # text people wrote can't look like this: its " are escaped


def host_name(name: str) -> str | None:
    """A booru's name as part of a host name. Those can't have _ in them, nor - at an end.
    None if it can't be one."""
    if name.startswith("_") or name.endswith("_") or name[2:4] == "__" or name in HOME:       # xn-- means something else
        return None
    return name.replace("_", "-")


def origin(name: str) -> str | None:
    """Where a booru here can also be found, as in https://giko.example.com. None if it can't."""
    label = host_name(name) if settings.subdomains else None
    scheme, _, domain = settings.base_url.partition("://")
    return f"{scheme}://{label}.{domain}" if label else None


def address(booru, path: str) -> str | None:
    """The short form, in full, of a path in a booru here."""
    where = origin(booru.name) if booru is not None and booru.local else None
    inside = short(booru.name, path) if where else None
    return where + inside if inside else None


def is_ours(url: str) -> bool:
    """Whether it's an address at one of our subdomains, which it's safe to send someone back to."""
    if not settings.subdomains:
        return False
    scheme, _, domain = settings.base_url.partition("://")
    return re.fullmatch(rf"{scheme}://[a-z0-9-]+\.{re.escape(domain)}(/[^\s\\]*)?", url) is not None


def cookie_domain() -> str | None:
    """With subdomains, one login counts at all of them."""
    return settings.domain.partition(":")[0] if settings.subdomains else None


def cookie_name(name: str) -> str:
    """Another name than without subdomains: browsers would keep the old cookie beside the new one, and send both."""
    return f"{name}_all" if settings.subdomains else name


def form_action() -> str:
    """Where a page's forms may lead, for the Content-Security-Policy. It counts where they're redirected to as well."""
    scheme, _, domain = settings.base_url.partition("://")
    return f"'self' {settings.base_url} {scheme}://*.{domain}" if settings.subdomains else "'self'"


def short(name: str, path: str) -> str | None:
    """/b/giko/794 as /794. None if it isn't in this booru, or if a browser would take the rest for another site."""
    long = f"/b/{name}"
    rest = path[len(long):]
    if not path.startswith(long) or (rest and rest[0] not in "/?#") or rest.startswith(("//", "/\\")):
        return None
    return rest if rest.startswith("/") else f"/{rest}"


def at_subdomain(path: str) -> str | None:
    """The short form, in full, of a path in any booru here. None if it isn't in one."""
    m = re.match(r"/b/([^/?#]+)", path)
    where = origin(m[1]) if m and valid_name(m[1]) else None          # one from elsewhere has an @, and stays
    inside = short(m[1], path) if where else None
    return where + inside if inside else None


def outward(name: str, path: str) -> str:
    """A path of the site, as a page on this booru's subdomain links to it."""
    if (inside := short(name, path)) is not None:
        return inside
    if path.startswith(SHARED):
        return path
    if path.startswith("/login?next=") and (back := short(name, unquote(path[len("/login?next="):]))):
        path = f"/login?next={quote((origin(name) or '') + back, safe='')}"      # come back here afterwards
    return at_subdomain(path) or settings.base_url + path


class Subdomains:
    """`segments`: what the first part of a path within a booru can be."""

    def __init__(self, app, segments: Iterable[str]):
        self.app, self.segments = app, frozenset(segments)

    def _booru(self, scope) -> str | None:
        """The booru whose subdomain was asked, "" for one that isn't a booru's, or None for the main address."""
        host = next((v.decode("latin-1").lower() for k, v in scope["headers"] if k == b"host"), "")
        label, dot, domain = host.partition(".")
        if not dot or domain != settings.domain:
            return "" if host.endswith(f".{settings.domain}") else None
        name = label.replace("-", "_")
        return name if valid_name(name) and host_name(name) == label else ""

    def _in_booru(self, path: str) -> bool:
        first = path.split("/")[1]
        return first == "" or first in self.segments or first.isdigit()

    async def __call__(self, scope, receive, send):
        if not settings.subdomains or scope["type"] != "http":
            return await self.app(scope, receive, send)
        if (name := self._booru(scope)) is None:
            return await self._main(scope, receive, send)
        path, query = scope["path"], scope.get("query_string", b"").decode("latin-1")
        query = f"?{query}" if query else ""
        raw = quote(path, safe="/@:,;=+!$&'()*~-._")
        if not name:
            return await _redirect(send, settings.base_url + raw + query)
        look = scope["method"] in ("GET", "HEAD")
        inside, shared = short(name, path), path.startswith(SHARED)
        if look and not shared:
            from .ap import wants_activitypub
            accept = next((v.decode("latin-1") for k, v in scope["headers"] if k == b"accept"), "")
            if inside is None and not self._in_booru(path):
                return await _redirect(send, settings.base_url + raw + query)           # settings, people, other boorus
            if wants_activitypub(accept):
                return await _redirect(send, settings.base_url + (raw if inside else f"/b/{name}{raw}".rstrip("/")) + query)
            if inside is not None:
                return await _redirect(send, short(name, raw) + query)
        if inside is None and not shared and self._in_booru(path) and (look or not path.startswith(FORMS)):
            path = f"/b/{name}{path}".rstrip("/")
            scope = {**scope, "path": path, "raw_path": quote(path, safe="/@:,;=+!$&'()*~-._").encode()}
        await self.app(scope, receive, _Answer(name, send))


    async def _main(self, scope, receive, send):
        """The main address. Browsers that open a booru's page here are sent to its subdomain; other software isn't."""
        from .ap import wants_activitypub
        host = next((v.decode("latin-1").lower() for k, v in scope["headers"] if k == b"host"), "")
        accept = next((v.decode("latin-1").lower() for k, v in scope["headers"] if k == b"accept"), "")
        if scope["method"] != "GET" or host != settings.domain or "text/html" not in accept or wants_activitypub(accept):
            return await self.app(scope, receive, send)
        path, query = scope["path"], scope.get("query_string", b"").decode("latin-1")
        if (there := at_subdomain(quote(path, safe="/@:,;=+!$&'()*~-._"))) and self._in_booru(short(path.split("/")[2], path) or ""):
            return await _redirect(send, there + (f"?{query}" if query else ""))
        await self.app(scope, receive, _Answer(None, send))


class _Answer:
    """Changes the links in a page, and where a redirect leads, on their way out. `name` is None at the main address."""

    def __init__(self, name: str | None, send):
        self.name, self.send, self.start, self.body = name, send, None, []

    async def __call__(self, message):
        if message["type"] == "http.response.start":
            headers = [(k, self._location(v) if k.lower() == b"location" else v) for k, v in message["headers"]]
            message = {**message, "headers": headers}
            if any(k.lower() == b"content-type" and v.startswith(b"text/html") for k, v in headers):
                self.start = message                       # until the page is whole: its length changes
                return
        elif message["type"] == "http.response.body" and self.start is not None:
            self.body.append(message.get("body", b""))
            if message.get("more_body"):
                return
            page = LINK.sub(self._link, b"".join(self.body).decode()).encode()
            headers = [(k, str(len(page)).encode() if k.lower() == b"content-length" else v) for k, v in self.start["headers"]]
            await self.send({**self.start, "headers": headers})
            message = {"type": "http.response.body", "body": page}
        await self.send(message)

    def _location(self, value: bytes) -> bytes:
        path = value.decode("latin-1")
        if self.name is None:
            return (at_subdomain(path) or path).encode("latin-1")
        return (outward(self.name, path) if path.startswith("/") and not path.startswith("//") else path).encode("latin-1")

    def _link(self, m: re.Match) -> str:
        kind, path = m.groups()
        if self.name is None:                              # its forms and files work where they are
            there = at_subdomain(path) if kind == "href" else None
            return f'href="{there}"' if there else m[0]
        if kind == "action" and path.startswith(FORMS):
            return m[0]
        return f'{kind}="{outward(self.name, path)}"'


async def _redirect(send, url: str) -> None:
    await send({"type": "http.response.start", "status": 302, "headers": [
        (b"location", url.encode("latin-1", "replace")), (b"content-length", b"0"), (b"vary", b"Accept")]})
    await send({"type": "http.response.body", "body": b""})


def segments_of(routes) -> set[str]:
    """The first part of each path within a booru, from the app's own list of addresses."""
    return {m[1] for r in routes if (m := re.match(r"/b/\{handle\}/([^/{]+)", getattr(r, "path", "")))}
