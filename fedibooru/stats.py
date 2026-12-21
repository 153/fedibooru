"""Numbers about a booru, or about every booru here, for its statistics page."""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Booru, Comment, Favourite, Post, Tag, User

TOP = 20


@dataclass
class Stats:
    posts: int = 0
    by_rating: dict[str, int] = field(default_factory=dict)
    by_kind: dict[str, int] = field(default_factory=dict)
    bytes: int = 0
    comments: int = 0
    favourites: int = 0
    tags: int = 0
    months: list[tuple[str, int]] = field(default_factory=list)     # "2026-12", uploads, the newest last
    uploaders: list[tuple[User, int]] = field(default_factory=list)
    top_tags: dict[str, list[Tag]] = field(default_factory=dict)    # type: the most used
    first: object = None


def of(db: Session, booru: Booru | None) -> Stats:
    s = Stats()
    live = [Post.status == "live"]
    live.append(Post.booru_id == booru.id if booru is not None
                else Post.booru_id.in_(select(Booru.id).where(Booru.deleted.is_(False), Booru.listed)))
    s.by_rating = dict(db.execute(select(Post.rating, func.count()).where(*live).group_by(Post.rating)).all())
    s.posts = sum(s.by_rating.values())
    kinds = db.execute(select(Post.media_type, func.count(), func.sum(Post.size)).where(*live).group_by(Post.media_type)).all()
    for media_type, n, size in kinds:
        kind = "sound" if media_type.startswith("audio/") else "video" if media_type.startswith("video/") else "picture"
        s.by_kind[kind] = s.by_kind.get(kind, 0) + n
        s.bytes += size or 0
    ids = select(Post.id).where(*live)
    s.comments = db.scalar(select(func.count()).select_from(Comment).where(Comment.post_id.in_(ids), Comment.status == "shown")) or 0
    s.favourites = db.scalar(select(func.count()).select_from(Favourite).where(Favourite.post_id.in_(ids))) or 0
    s.first = db.scalar(select(func.min(Post.published_at)).where(*live))
    month = func.strftime("%Y-%m", Post.published_at)
    s.months = [(m, n) for m, n in db.execute(select(month, func.count()).where(*live).group_by(month).order_by(month.desc()).limit(12)).all()][::-1]
    rows = db.execute(select(Post.uploader_id, func.count()).where(*live, Post.uploader_id.is_not(None))
                      .group_by(Post.uploader_id).order_by(func.count().desc()).limit(TOP)).all()
    people = {u.id: u for u in db.scalars(select(User).where(User.id.in_([i for i, _ in rows])))}
    s.uploaders = [(people[i], n) for i, n in rows if i in people and not people[i].deleted]
    in_boorus = [Tag.booru_id == booru.id] if booru is not None else [Tag.booru_id.in_(select(Booru.id).where(Booru.deleted.is_(False), Booru.listed))]
    s.tags = db.scalar(select(func.count(func.distinct(Tag.name))).where(*in_boorus, Tag.count > 0)) or 0
    from .tags import TYPES
    for kind in TYPES:
        rows = db.execute(select(Tag.name, func.sum(Tag.count).label("n")).where(*in_boorus, Tag.type == kind, Tag.count > 0)
                          .group_by(Tag.name).order_by(func.sum(Tag.count).desc(), Tag.name).limit(TOP)).all()
        if rows:
            s.top_tags[kind] = rows
    return s
