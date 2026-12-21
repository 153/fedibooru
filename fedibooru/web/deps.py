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

from .. import __version__, boorus, reports, tags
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
    return (themes.valid(request.cookies.get(THEME_COOKIE)) or themes.valid(request.cookies.get("mode")) or "auto",
            themes.valid_accent(request.cookies.get(ACCENT_COOKIE)))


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


def flash(request: Request, message: str, kind: str = "info") -> None:
    request.session["flash"] = [*request.session.get("flash", []), [kind, message]]


def address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def safe_path(path: str | None) -> str:
    """Somewhere on this site to go back to."""
    path = path or "/"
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
    mine = boorus_of(user)
    held = db.scalar(select(func.count()).select_from(Post).where(Post.status == "held", Post.booru_id.in_(mine))) or 0
    held += db.scalar(select(func.count()).select_from(Comment).join(Post, Comment.post_id == Post.id)
                      .where(Comment.status == "held", Post.booru_id.in_(mine))) or 0
    from .. import flags
    return held + len(reports.waiting(db, user)) + len(flags.waiting(db, mine))


def boorus_of(user: User):
    """The ids of the boorus here that they moderate. An admin can moderate all, but is only told about their own."""
    from ..models import Role
    return select(Role.booru_id).join(Booru, Role.booru_id == Booru.id).where(
        Role.user_id == user.id, Role.role == "moderator", Booru.local, Booru.deleted.is_(False))


templates.env.filters.update(ago=ago, size=size, full_time=lambda dt: f"{dt:%Y-%m-%d %H:%M} UTC" if dt else "",
                             text=lambda value, path="": Markup(to_html(value or "", path)),
                             words=lambda name: name.replace("_", " "))
templates.env.globals.update(static_url=static_url, settings=settings, version=__version__, many=many, link_to=link_to,
                             RATINGS=RATINGS, TAG_TYPES=tags.TYPES, UPLOAD_POLICIES=boorus.UPLOAD_POLICIES,
                             COMMENT_POLICIES=boorus.COMMENT_POLICIES, ACCENTS=boorus.ACCENTS, ROLES=boorus.ROLES,
                             REPORT_KINDS=reports.KINDS)


def render(request: Request, name: str, user: User | None, status: int = 200, **ctx):
    waiting = unread = 0
    if user is not None:
        with SessionLocal() as db:
            waiting = duties(db, user)
            from ..messages import unread as unread_of
            unread = unread_of(db, user)
            if ctx.get("booru") is not None and "moderates" not in ctx:
                ctx["moderates"] = boorus.moderates(db, user, ctx["booru"])
    from .. import themes
    theme, accent = look_of(request, user)
    booru = ctx.get("booru")
    own = booru is not None and booru.local and not (user is not None and user.own_look)
    ctx.update(user=user, csrf=csrf_token(request), flashes=request.session.pop("flash", []), duties=waiting, unread=unread,
               theme=theme, accent=accent, themes=themes.THEMES, accent_presets=themes.ACCENT_PRESETS,
               booru_accent=booru.accent if booru is not None and not (user is not None and user.own_look) else "",
               booru_css=own and bool(booru.css),
               here=request.url.path + (f"?{request.url.query}" if request.url.query else ""))
    response = templates.TemplateResponse(request, name, ctx, status_code=status)
    response.headers["Vary"] = "Accept, Cookie"
    response.headers["Cache-Control"] = "no-cache"
    return response
