"""The admins' list of accounts: who's here, and how much each has done."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from .models import Booru, Comment, Post, Role, User, utcnow

SORTS = {"new": "newest first", "old": "oldest first", "name": "by name", "active": "last active", "posts": "most posts",
         "waiting": "most waiting", "removed": "most removed", "comments": "most comments", "space": "most space"}
SHOWS = {"": "everyone", "suspended": "suspended", "admins": "admins", "waiting": "with posts waiting", "quiet": "who never posted or commented"}
SIZE = 50


@dataclass
class Row:
    user: User
    posts: int                      # shown or waiting, on boorus here
    waiting: int
    removed: int                    # by moderators
    comments: int
    space: int                      # bytes
    active: datetime | None         # their last upload or comment
    moderates: int = 0


def listed(db: Session, here: bool = True, q: str = "", show: str = "", sort: str = "new", page: int = 1,
           only: list[int] | None = None) -> tuple[list[Row], int]:
    """A page of accounts, and how many there are in all. `only`: just these ids."""
    local = select(Booru.id).where(Booru.local)
    kept = Post.status != "removed"
    p = select(Post.uploader_id.label("who"), func.sum(case((kept, 1), else_=0)).label("posts"),
               func.sum(case((Post.status == "held", 1), else_=0)).label("waiting"),
               func.sum(case((and_(Post.status == "removed", Post.taken_down), 1), else_=0)).label("removed"),
               func.sum(case((kept, Post.size), else_=0)).label("space"),
               func.max(Post.published_at).label("last")).where(Post.booru_id.in_(local)).group_by(Post.uploader_id).subquery()
    c = select(Comment.author_id.label("who"), func.count().label("comments"), func.max(Comment.published_at).label("last")) \
        .join(Post, Comment.post_id == Post.id).where(Post.booru_id.in_(local), Comment.status.in_(("shown", "held"))) \
        .group_by(Comment.author_id).subquery()
    num = lambda column: func.coalesce(column, 0)
    active = case((c.c.last.is_(None), p.c.last), (p.c.last.is_(None), c.c.last), (p.c.last > c.c.last, p.c.last), else_=c.c.last)

    where = [User.is_bot.is_(False), User.deleted.is_(False)]
    where.append(User.id.in_(only) if only is not None else User.local.is_(here))
    if q := q.strip().lower().lstrip("@"):
        name, _, domain = q.partition("@")
        where.append(or_(User.username.contains(name, autoescape=True),
                         *([] if domain else [func.lower(User.display_name).contains(name, autoescape=True)])))
        if domain:
            where.append(User.domain.contains(domain, autoescape=True))
    if show == "suspended":
        where += [User.suspended_flag, or_(User.suspended_until.is_(None), User.suspended_until > utcnow())]
    elif show == "admins":
        where.append(User.is_admin)
    elif show == "waiting":
        where.append(num(p.c.waiting) > 0)
    elif show == "quiet":
        where += [num(p.c.posts) == 0, num(c.c.comments) == 0]

    order = {"old": User.id, "name": User.username, "active": active.desc().nulls_last(), "posts": num(p.c.posts).desc(),
             "waiting": num(p.c.waiting).desc(), "removed": num(p.c.removed).desc(), "comments": num(c.c.comments).desc(),
             "space": num(p.c.space).desc()}.get(sort)
    joined = lambda query: query.outerjoin(p, p.c.who == User.id).outerjoin(c, c.c.who == User.id).where(*where)
    total = db.scalar(joined(select(func.count(User.id)).select_from(User))) or 0
    found = db.execute(joined(select(User, num(p.c.posts), num(p.c.waiting), num(p.c.removed), num(c.c.comments), num(p.c.space), active))
                       .order_by(*([] if order is None else [order]), User.id.desc()).limit(SIZE).offset((page - 1) * SIZE)).all()
    rows = [Row(*r) for r in found]
    moderates = dict(db.execute(select(Role.user_id, func.count()).where(
        Role.role == "moderator", Role.user_id.in_([r.user.id for r in rows]), Role.booru_id.in_(local)).group_by(Role.user_id)).all())
    for r in rows:
        r.moderates = moderates.get(r.user.id, 0)
    return rows, total
