"""Pools, ordered sets of posts such as a comic's pages, and parent and child posts, such as a picture's variations.
Both are kept in boorus here; whoever may tag a booru's posts may change them, and its moderators may delete pools."""

from __future__ import annotations

import re

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import boorus, filters
from .errors import ServiceError
from .models import Booru, Pool, PoolPost, Post, TagChange, User, utcnow
from .text import clean_line, clean_text

MOST_POSTS = 2000              # in one pool
MOST_POOLS = 5000              # in one booru


def _may_change(db: Session, user: User, booru: Booru) -> None:
    if not booru.local:
        raise ServiceError("Pools are kept on the booru's own server.", 400)
    boorus.may_upload(db, user, booru)


def get(db: Session, booru: Booru, pool_id: int) -> Pool:
    pool = db.get(Pool, pool_id)
    if pool is None or pool.booru_id != booru.id:
        raise ServiceError("There's no such pool.", 404)
    return pool


def listed(db: Session, booru: Booru) -> list[tuple[Pool, int]]:
    """Every pool, the most recently changed first, with how many live posts it has."""
    n = (select(func.count()).select_from(PoolPost).join(Post, Post.id == PoolPost.post_id)
         .where(PoolPost.pool_id == Pool.id, Post.status == "live").scalar_subquery())
    return [(p, c) for p, c in db.execute(select(Pool, n).where(Pool.booru_id == booru.id).order_by(Pool.updated_at.desc()))]


def posts_in(db: Session, pool: Pool, ratings: list[str] | None = None) -> list[Post]:
    query = (select(Post).join(PoolPost, PoolPost.post_id == Post.id).where(PoolPost.pool_id == pool.id, Post.status == "live")
             .order_by(PoolPost.position))
    if ratings is not None:
        query = query.where(Post.rating.in_(ratings))
    return list(db.scalars(query))


def of_post(db: Session, post: Post) -> list[Pool]:
    return list(db.scalars(select(Pool).join(PoolPost, PoolPost.pool_id == Pool.id).where(PoolPost.post_id == post.id)
                           .order_by(Pool.name)))


def beside(db: Session, pool: Pool, post: Post, ratings: list[str]) -> tuple[Post | None, Post | None]:
    """The posts before and after this one in the pool."""
    found = posts_in(db, pool, ratings)
    ids = [p.id for p in found]
    if post.id not in ids:
        return None, None
    at = ids.index(post.id)
    return (found[at - 1] if at > 0 else None), (found[at + 1] if at + 1 < len(found) else None)


def create(db: Session, user: User, booru: Booru, name: str, description: str = "") -> Pool:
    _may_change(db, user, booru)
    name = clean_line(name, 200)
    if not name:
        raise ServiceError("Give the pool a name.")
    filters.refuse(db, user, booru, name, description, queue=False)
    if (db.scalar(select(func.count()).select_from(Pool).where(Pool.booru_id == booru.id)) or 0) >= MOST_POOLS:
        raise ServiceError(f"A booru can have up to {MOST_POOLS:,} pools.")
    pool = Pool(booru_id=booru.id, name=name, description=clean_text(description, 5000), user_id=user.id)
    db.add(pool)
    boorus.log(db, booru, user, f"made the pool “{name}”")
    db.commit()
    return pool


def update(db: Session, user: User, pool: Pool, name: str, description: str, order: str | None) -> list[str]:
    """Change the name, description and, given `order` (post numbers, in order), which posts are in it.
    Returns the numbers that couldn't be put in."""
    _may_change(db, user, pool.booru)
    name = clean_line(name, 200)
    if not name:
        raise ServiceError("Give the pool a name.")
    filters.refuse(db, user, pool.booru, name, description, queue=False, before=f"{pool.name} {pool.description}")
    pool.name, pool.description = name, clean_text(description, 5000)
    left_out = []
    if order is not None:
        numbers = list(dict.fromkeys(int(n) for n in re.findall(r"\d{1,12}", order)))
        if len(numbers) > MOST_POSTS:
            raise ServiceError(f"A pool can have up to {MOST_POSTS:,} posts.")
        found = {p.number: p for p in db.scalars(select(Post).where(Post.booru_id == pool.booru_id, Post.number.in_(numbers),
                                                                      Post.status != "removed"))}
        left_out = [str(n) for n in numbers if n not in found]
        db.execute(delete(PoolPost).where(PoolPost.pool_id == pool.id))
        for i, n in enumerate(n for n in numbers if n in found):
            db.add(PoolPost(pool_id=pool.id, post_id=found[n].id, position=i))
    pool.updated_at = utcnow()
    db.commit()
    return left_out


def add(db: Session, user: User, pool: Pool, post: Post) -> bool:
    """Put a post at the end of a pool. False if it was there already."""
    _may_change(db, user, pool.booru)
    if post.booru_id != pool.booru_id:
        raise ServiceError("A pool only has posts from its own booru.")
    if db.get(PoolPost, (pool.id, post.id)):
        return False
    count, last = db.execute(select(func.count(), func.max(PoolPost.position)).where(PoolPost.pool_id == pool.id)).one()
    if count >= MOST_POSTS:
        raise ServiceError(f"A pool can have up to {MOST_POSTS:,} posts.")
    db.add(PoolPost(pool_id=pool.id, post_id=post.id, position=(last or 0) + 1))
    pool.updated_at = utcnow()
    db.commit()
    return True


def take_out(db: Session, user: User, pool: Pool, post: Post) -> None:
    _may_change(db, user, pool.booru)
    db.execute(delete(PoolPost).where(PoolPost.pool_id == pool.id, PoolPost.post_id == post.id))
    pool.updated_at = utcnow()
    db.commit()


def delete_pool(db: Session, user: User, pool: Pool) -> None:
    """The posts stay."""
    boorus.must_moderate(db, user, pool.booru)
    db.execute(delete(PoolPost).where(PoolPost.pool_id == pool.id))
    boorus.log(db, pool.booru, user, f"deleted the pool “{pool.name}”")
    db.delete(pool)
    db.commit()


# ---- parents and children -------------------------------------------------------------------------------


def children(db: Session, post: Post, ratings: list[str]) -> list[Post]:
    return list(db.scalars(select(Post).where(Post.parent_id == post.id, Post.status == "live", Post.rating.in_(ratings))
                           .order_by(Post.number)))


def set_parent(db: Session, user: User, post: Post, number: int | None) -> None:
    """Make another post in the booru this one's parent, or (None) take its parent away."""
    _may_change(db, user, post.booru)
    if post.tags_locked and not boorus.moderates(db, user, post.booru):
        raise ServiceError("A moderator has locked this post.", 403)
    before = db.get(Post, post.parent_id) if post.parent_id else None
    if number is None:
        parent = None
    else:
        parent = db.scalar(select(Post).where(Post.booru_id == post.booru_id, Post.number == number, Post.status != "removed"))
        if parent is None:
            raise ServiceError(f"There's no post {number} in this booru.", 404)
        if parent.id == post.id:
            raise ServiceError("A post can't be its own parent.")
        up, seen = parent, set()
        while up is not None and up.id not in seen:                    # no circles: A's parent B whose parent is A
            if up.parent_id == post.id:
                raise ServiceError(f"Post {number} is already one of this post's children, or theirs.")
            seen.add(up.id)
            up = db.get(Post, up.parent_id) if up.parent_id else None
    if (before.id if before else None) == (parent.id if parent else None):
        return
    post.parent_id = parent.id if parent else None
    note = f"parent: post {parent.number}" if parent else f"no longer a child of post {before.number}"
    db.add(TagChange(post_id=post.id, user_id=user.id, note=note))
    db.commit()
