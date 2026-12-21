"""Telling someone why their post was turned down or removed, and the reasons a booru's moderators choose from."""
from __future__ import annotations

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .models import Booru, Notice, Post, User, utcnow
from .text import clean_text

USUAL_REASONS = ("Needs better tags", "Wrong rating", "Doesn't fit this booru", "Breaks this booru's rules",
                 "Too small or blurry", "Needs a source")
MOST_REASONS = 9           # one for each number key on the review page


def reasons_of(booru: Booru) -> list[str]:
    return [line for line in booru.turn_down_reasons.splitlines() if line.strip()] or list(USUAL_REASONS)


def clean_reasons(text: str) -> str:
    """Moderators' own reasons: one a line, at most nine. The usual ones written back unchanged count as none."""
    lines = list(dict.fromkeys(clean_text(line, 120) for line in text.splitlines() if line.strip()))[:MOST_REASONS]
    return "" if tuple(lines) == USUAL_REASONS else "\n".join(lines)


def tell(db: Session, post: Post, by: User, reason: str, held: bool) -> None:
    """When a moderator takes away someone else's post, the one who sent it is told. Only for people and boorus here:
    another server's people are answered the fediverse way."""
    uploader = post.uploader
    if uploader is None or uploader.id == by.id or not uploader.local or uploader.deleted or not post.booru.local:
        return
    db.add(Notice(user_id=uploader.id, booru_id=post.booru_id, kind="turned_down" if held else "removed",
                  post_number=post.number, reason=clean_text(reason, 500)))


def of(db: Session, user: User, limit: int = 30) -> list[Notice]:
    return list(db.scalars(select(Notice).where(Notice.user_id == user.id).order_by(Notice.id.desc()).limit(limit)))


def unread(db: Session, user: User) -> int:
    return db.scalar(select(func.count()).select_from(Notice).where(Notice.user_id == user.id, Notice.read_at.is_(None))) or 0


def mark_read(db: Session, user: User) -> None:
    db.execute(update(Notice).where(Notice.user_id == user.id, Notice.read_at.is_(None)).values(read_at=utcnow()))
    db.commit()
