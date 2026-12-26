"""Logging in, form checks, and drawing pages."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import Depends, HTTPException, Request
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import __version__, boorus, reports, subdomains, tags
from ..config import RATINGS, settings
from ..db import SessionLocal, get_db
from ..models import Booru, Comment, Post, User, utcnow
from ..text import to_html

HERE = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(HERE / "templates"))
THEME_COOKIE, ACCENT_COOKIE = "theme", "accent"


def look_of(request: Request, user: User | None) -> tuple[str, str | None]:
    """The theme and accent this person chose: on their account, or in cookies when logged out. ("mode" is what the
    light and dark choice was called before there were themes.)"""
    from .. import themes
    if user is not None and user.local:
        return themes.valid(user.theme) or "auto", themes.valid_accent(user.accent)
    return (themes.valid(request.cookies.get(subdomains.cookie_name(THEME_COOKIE))) or themes.valid(request.cookies.get("mode")) or "auto",
            themes.valid_accent(request.cookies.get(subdomains.cookie_name(ACCENT_COOKIE))))


class LoginRequired(Exception):
    pass


def current_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    uid = request.session.get("uid")
    user = db.get(User, uid) if uid else None
    if user is None or not user.local or user.deleted or user.suspended or request.session.get("sv") != user.session_version:
        request.session.pop("uid", None)
        return None
    return user


def require_user(user: User | None = Depends(current_user)) -> User:
    if user is None:
        raise LoginRequired()
    return user


def start_session(request: Request, user: User) -> None:
    request.session.clear()
    request.session.update(uid=user.id, sv=user.session_version)


def csrf_token(request: Request) -> str:
    if not request.session.get("csrf"):
        request.session["csrf"] = secrets.token_urlsafe(24)
    return request.session["csrf"]


async def verify_csrf(request: Request) -> None:
    sent = str((await request.form()).get("csrf") or "")
    expected = request.session.get("csrf") or ""
    if not expected or not hmac.compare_digest(sent.encode(), expected.encode()):
        raise HTTPException(403, "This form has expired. Go back, reload the page and try again.")


FORM = [Depends(verify_csrf)]


def flash(request: Request, message: str, kind: str = "info", undo: tuple[str, dict] | None = None) -> None:
    """A message on the next page. Kind "done" is a short one that fades away by itself; undo is where to post, and
    what, to take the action back, shown as an Undo button."""
    request.session["flash"] = [*request.session.get("flash", []), [kind, message, *(undo or ())]]


def address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def safe_path(path: str | None) -> str:
    """Somewhere on this site to go back to."""
    path = path or "/"
    if subdomains.is_ours(path):
        return path
    return path if path.startswith("/") and not path.startswith(("//", "/\\")) and "\n" not in path else "/"


# ---- templates ------------------------------------------------------------------------------------

_versions: dict[str, str] = {}


def static_url(name: str) -> str:
    if name not in _versions:
        _versions[name] = hashlib.sha256((HERE / "static" / name).read_bytes()).hexdigest()[:10]
    return f"/static/{name}?v={_versions[name]}"


def ago(dt: datetime | None) -> str:
    if dt is None:
        return ""
    seconds = int((utcnow() - dt).total_seconds())
    for size, word in ((31536000, "year"), (2592000, "month"), (86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            n = seconds // size
            return f"{n} {word}{'s' if n > 1 else ''} ago"
    return "just now"


def size(n: int) -> str:
    return f"{n / 1_000_000:.1f} MB" if n >= 1_000_000 else f"{max(1, round(n / 1000))} KB"


def many(n: int, one: str, more: str) -> str:
    return f"{n:,} {one if n == 1 else more}"


def link_to(path: str, **query) -> str:
    query = {k: v for k, v in query.items() if v not in (None, "", 1)}
    return path + (f"?{urlencode(query, quote_via=quote)}" if query else "")


def duties(db: Session, user: User) -> int:
    """How much waits for this person as a moderator or admin."""
    from .. import needs
    return needs.count(db, user)


def boorus_of(user: User):
    from .. import needs
    return needs.boorus_of(user)


templates.env.filters.update(ago=ago, size=size, full_time=lambda dt: f"{dt:%Y-%m-%d %H:%M} UTC" if dt else "",
                             text=lambda value, path="": Markup(to_html(value or "", path)),
                             words=lambda name: name.replace("_", " "))
templates.env.globals.update(static_url=static_url, short_address=subdomains.address, settings=settings, version=__version__, many=many, link_to=link_to,
                             RATINGS=RATINGS, TAG_TYPES=tags.TYPES, UPLOAD_POLICIES=boorus.UPLOAD_POLICIES,
                             COMMENT_POLICIES=boorus.COMMENT_POLICIES, ACCENTS=boorus.ACCENTS, ROLES=boorus.ROLES,
                             REPORT_KINDS=reports.KINDS, ADMIN_TABS=(
                                 ("general", "/admin", "General"), ("users", "/admin/people", "Users"), ("joining", "/admin/joining", "Signing up"),
                                 ("uploads", "/admin/uploads", "Uploads"), ("spam", "/admin/spam", "Spam"), ("servers", "/admin/servers", "Servers"),
                                 ("networks", "/admin/networks", "Networks"), ("files", "/admin/banned-files", "Banned pictures"),
                                 ("messages", "/admin/messages", "Reported messages"), ("artists", "/admin/artists", "Artist claims")))


def render(request: Request, name: str, user: User | None, status: int = 200, **ctx):
    waiting = unread = 0
    moderator = False
    if user is not None:
        with SessionLocal() as db:
            waiting = duties(db, user)
            from .. import needs
            moderator = user.is_admin or waiting > 0 or db.scalar(select(needs.boorus_of(user).limit(1).exists())) or False
            from ..messages import unread as unread_of
            unread = unread_of(db, user)
            if ctx.get("booru") is not None and "moderates" not in ctx:
                ctx["moderates"] = boorus.moderates(db, user, ctx["booru"])
    from .. import themes
    theme, accent = look_of(request, user)
    booru = ctx.get("booru")
    own = booru is not None and booru.local and not (user is not None and user.own_look)
    ctx.update(user=user, csrf=csrf_token(request), flashes=request.session.pop("flash", []), duties=waiting, unread=unread, moderator=moderator,
               theme=theme, accent=accent, themes=themes.THEMES, accent_presets=themes.ACCENT_PRESETS,
               booru_accent=booru.accent if booru is not None and not (user is not None and user.own_look) else "",
               booru_css=own and bool(booru.css),
               here=request.url.path + (f"?{request.url.query}" if request.url.query else ""))
    response = templates.TemplateResponse(request, name, ctx, status_code=status)
    response.headers["Vary"] = "Accept, Cookie"
    response.headers["Cache-Control"] = "no-cache"
    return response
