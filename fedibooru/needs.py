"""What waits for a moderator or admin, all in one place: pictures and comments to approve, flags,
suggested aliases and implications, reports, and for admins, claims to be an artist and reported messages."""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import flags, reports, suggestions
from .models import ArtistClaim, Booru, Comment, Message, Post, Role, User

SHOWN = 8            # waiting pictures shown for each booru


@dataclass
class Waiting:
    booru: Booru
    pictures: int = 0
    comments: int = 0
    flags: int = 0
    alike: int = 0                   # pairs of pictures that look very alike
    suggestions: int = 0             # aliases and implications that members ask for
    first: list[Post] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.pictures + self.comments + self.flags + self.alike + self.suggestions


@dataclass
class Needs:
    boorus: list[Waiting]
    quiet: list[Booru]
    reports: list
    claims: int = 0
    messages: int = 0

    @property
    def total(self) -> int:
        return sum(w.total for w in self.boorus) + len(self.reports) + self.claims + self.messages


def boorus_of(user: User):
    """The ids of the boorus here that they moderate. An admin can moderate all, but is only told about their own."""
    return select(Role.booru_id).join(Booru, Role.booru_id == Booru.id).where(
        Role.user_id == user.id, Role.role == "moderator", Booru.local, Booru.deleted.is_(False))


def _admin_counts(db: Session, user: User) -> tuple[int, int]:
    if not user.is_admin:
        return 0, 0
    claims = db.scalar(select(func.count()).select_from(ArtistClaim).where(ArtistClaim.status == "open")) or 0
    messages = db.scalar(select(func.count()).select_from(Message).where(Message.reported_at.is_not(None))) or 0
    return claims, messages


def count(db: Session, user: User) -> int:
    """How much waits for them: the number by their name in the menu."""
    mine = boorus_of(user)
    held = db.scalar(select(func.count()).select_from(Post).where(Post.status == "held", Post.booru_id.in_(mine))) or 0
    held += db.scalar(select(func.count()).select_from(Comment).join(Post, Comment.post_id == Post.id)
                      .where(Comment.status == "held", Post.booru_id.in_(mine))) or 0
    from . import alike
    pairs = sum(alike.count(db, mine).values())
    return held + len(reports.waiting(db, user)) + len(flags.waiting(db, mine)) + pairs + suggestions.count(db, mine) + sum(_admin_counts(db, user))


def of(db: Session, user: User) -> Needs:
    from . import alike
    busy, quiet = [], []
    for booru in db.scalars(select(Booru).where(Booru.id.in_(boorus_of(user))).order_by(Booru.title)):
        held = select(Post).where(Post.booru_id == booru.id, Post.status == "held")
        w = Waiting(booru,
                    pictures=db.scalar(select(func.count()).select_from(held.subquery())) or 0,
                    comments=db.scalar(select(func.count()).select_from(Comment).join(Post, Comment.post_id == Post.id)
                                       .where(Post.booru_id == booru.id, Comment.status == "held")) or 0,
                    flags=len(flags.waiting(db, [booru.id])),
                    alike=alike.count(db, [booru.id]).get(booru.id, 0),
                    suggestions=suggestions.count(db, [booru.id]),
                    first=list(db.scalars(held.order_by(Post.id).limit(SHOWN))))
        (busy if w.total else quiet).append(w if w.total else booru)
    claims, messages = _admin_counts(db, user)
    return Needs(busy, quiet, reports.waiting(db, user), claims, messages)
