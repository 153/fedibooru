"""Moderator notes: what moderators want each other to know about someone, such as a warning they were given. A
booru's notes are for its moderators, and the server's for its admins. The person never sees them, and they're never
sent to other servers.
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import boorus
from .errors import ServiceError
from .models import Booru, ModNote, User
from .text import clean_text

LONGEST = 2000


def _may(db: Session, user: User, booru: Booru | None) -> None:
    if booru is None:
        if not user.is_admin:
            raise ServiceError("Only admins can do that.", 403)
    else:
        boorus.must_moderate(db, user, booru)


def _where(booru: Booru | None):
    return ModNote.booru_id == booru.id if booru is not None else ModNote.booru_id.is_(None)


def about(db: Session, user: User, booru: Booru | None, who: User) -> list[ModNote]:
    _may(db, user, booru)
    return list(db.scalars(select(ModNote).where(_where(booru), ModNote.about_id == who.id).order_by(ModNote.id.desc())))


def counts(db: Session, booru: Booru | None, ids) -> dict[int, int]:
    ids = list(ids)
    if not ids:
        return {}
    return dict(db.execute(select(ModNote.about_id, func.count()).where(_where(booru), ModNote.about_id.in_(ids))
                           .group_by(ModNote.about_id)).all())


def add(db: Session, user: User, booru: Booru | None, who: User, text: str) -> ModNote:
    _may(db, user, booru)
    text = clean_text(text, LONGEST)
    if not text:
        raise ServiceError("Write something first.")
    note = ModNote(booru_id=booru.id if booru else None, about_id=who.id, author_id=user.id, text=text)
    db.add(note)
    db.commit()
    return note


def delete(db: Session, user: User, note: ModNote) -> None:
    booru = db.get(Booru, note.booru_id) if note.booru_id else None
    _may(db, user, booru)
    db.delete(note)
    db.commit()
