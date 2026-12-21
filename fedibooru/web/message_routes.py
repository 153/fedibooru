"""Pages for direct messages. See messages.py."""

from __future__ import annotations

import logging
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from .. import accounts, messages
from ..ap import remote
from ..ap.remote import FetchError
from ..config import settings
from ..db import get_db
from ..errors import ServiceError
from ..models import Message, User
from .account_routes import require_admin
from .deps import FORM, flash, render, require_user
from .routes import _may_fetch

router = APIRouter()
log = logging.getLogger("fedibooru.messages")


def go(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


def path_of(other: User) -> str:
    return "/messages/" + quote(other.username if other.local else f"{other.username}@{other.domain}")


def person_at(request: Request, db: Session, user: User, handle: str) -> User:
    """Someone here, or anywhere: one this server doesn't know yet is looked up on their server."""
    name, _, domain = handle.strip().lstrip("@").partition("@")
    domain = domain.lower() or settings.domain
    if domain == settings.domain:
        who = accounts.find_local(db, name)
    else:
        who = accounts.find_handle(db, f"{name}@{domain}")
        if who is not None and who.inbox and not who.deleted:
            try:
                found = remote.get_actor(db, who.ap_id)       # fetched again if it's been a while
                if isinstance(found, User):
                    who = found
                db.commit()
            except FetchError:
                db.rollback()
        if who is None or not who.inbox:
            if remote.is_blocked(db, domain):
                raise ServiceError(f"This server has blocked {domain}.", 403)
            _may_fetch(request, user)
            try:
                found = remote.get_actor(db, remote.webfinger(db, name, domain))
            except FetchError as e:
                db.rollback()
                raise ServiceError(f"Couldn't find @{name}@{domain}. {e}", 404) from None
            if not isinstance(found, User):
                raise ServiceError(f"@{name}@{domain} is a booru, not a person.", 400)
            db.commit()
            who = found
    if who is None or who.deleted:
        raise ServiceError("Nobody by that name.", 404)
    return who


@router.get("/messages")
def inbox_page(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    from .. import notices
    told = notices.of(db, user)
    page = render(request, "messages.html", user, talks=messages.conversations(db, user), blocked=messages.blocked(db, user),
                  FROM=messages.FROM, told=told)
    notices.mark_read(db, user)                    # shown now; the count by their name goes once they've been seen
    return page


@router.get("/messages/to")
def open_thread(who: str = "", user: User = Depends(require_user)):
    return go("/messages/" + quote(who.strip().lstrip("@")) if who.strip() else "/messages")


@router.post("/messages/settings", dependencies=FORM)
def message_settings(request: Request, messages_from: str = Form(""), user: User = Depends(require_user), db: Session = Depends(get_db)):
    messages.set_from(db, user, messages_from)
    flash(request, "Saved.")
    return go("/messages#who-may")


@router.get("/messages/{handle}")
def thread_page(request: Request, handle: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    other = person_at(request, db, user, handle)
    blocked = messages.blocks(db, user, other)
    why_not = ""
    try:
        messages.may_send(db, user, other)
    except ServiceError as e:
        why_not = e.message
    return render(request, "thread.html", user, other=other, rows=messages.thread(db, user, other), blocked=blocked,
                  may_write=not why_not and not blocked, why_not=why_not)


@router.post("/messages/{handle}", dependencies=FORM)
def send(request: Request, handle: str, text: str = Form(""), user: User = Depends(require_user), db: Session = Depends(get_db)):
    other = person_at(request, db, user, handle)
    messages.send(db, user, other, text)
    return go(path_of(other))


@router.post("/messages/{handle}/block", dependencies=FORM)
def block(request: Request, handle: str, action: str = Form("block"), user: User = Depends(require_user), db: Session = Depends(get_db)):
    other = person_at(request, db, user, handle)
    if action == "unblock":
        messages.unblock(db, user, other)
        flash(request, f"Unblocked {other.handle}.", "done", undo=(f"/messages/{handle}/block", {"action": "block"}))
    else:
        messages.block(db, user, other)
        flash(request, f"Blocked {other.handle}. They aren't told.", "done", undo=(f"/messages/{handle}/block", {"action": "unblock"}))
    return go(path_of(other))


@router.post("/messages/m/{message_id}", dependencies=FORM)
def act_on(request: Request, message_id: int, action: str = Form(""), reason: str = Form(""), forward: bool = Form(False),
           user: User = Depends(require_user), db: Session = Depends(get_db)):
    message = db.get(Message, message_id)
    if message is None or user.id not in (message.sender_id, message.recipient_id):
        raise ServiceError("There's no such message.", 404)
    other = message.recipient if message.sender_id == user.id else message.sender
    if action == "unsend":
        messages.unsend(db, user, message)
        flash(request, "Taken back.")
    elif action == "hide":
        messages.hide(db, user, message)
    elif action == "report":
        messages.report(db, user, message, reason, forward)
        flash(request, "Reported. The admins will look at it. You can block them too.")
    else:
        raise ServiceError("Choose what to do.")
    return go(path_of(other))


@router.get("/admin/messages")
def reported_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    return render(request, "reported_messages.html", user, rows=messages.reported(db))


@router.post("/admin/messages/{message_id}", dependencies=FORM)
def dismiss(request: Request, message_id: int, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    message = db.get(Message, message_id)
    if message is None:
        raise ServiceError("There's no such message.", 404)
    messages.dismiss_report(db, user, message)
    return go("/admin/messages")
