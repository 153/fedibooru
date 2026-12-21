"""Flags: asking in the open, with a reason, for a post to be removed. Unlike a report, which goes quietly to the
moderators, a flag is shown on the post for everyone, so others can see why and say what they think in the comments.
A moderator then removes the post or keeps it. Only for posts in boorus here: for others, there are reports."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import boorus, posts, ratelimit
from .errors import ServiceError
from .models import Booru, Flag, Post, User, utcnow
from .text import clean_text

SHORTEST, LONGEST = 5, 1000


def open_on(db: Session, post: Post) -> list[Flag]:
    return list(db.scalars(select(Flag).where(Flag.post_id == post.id, Flag.open).order_by(Flag.id)))


def last_kept(db: Session, post: Post) -> Flag | None:
    return db.scalar(select(Flag).where(Flag.post_id == post.id, Flag.outcome == "kept").order_by(Flag.id.desc()).limit(1))


def add(db: Session, user: User, post: Post, reason: str) -> Flag:
    if not post.booru.local:
        raise ServiceError("Only posts on this server can be flagged. Report this one instead.")
    if post.status != "live":
        raise ServiceError("This post isn't shown, so it can't be flagged.")
    boorus.may_take_part(db, user, post.booru)
    reason = clean_text(reason, LONGEST)
    if len(reason) < SHORTEST:
        raise ServiceError("Say why it should be removed.")
    if db.scalar(select(Flag.id).where(Flag.post_id == post.id, Flag.user_id == user.id, Flag.open)):
        raise ServiceError("You've flagged this post already.")
    if wait := ratelimit.flags.wait((user.id,)):
        raise ServiceError(f"That's many flags in a short time. Try again in {ratelimit.minutes(wait)}.", 429, wait)
    ratelimit.flags.count((user.id,))
    flag = Flag(post_id=post.id, user_id=user.id, reason=reason)
    db.add(flag)
    db.flush()
    _hide_if_enough(db, post)
    db.commit()
    return flag


def _hide_if_enough(db: Session, post: Post) -> None:
    """Hide a post once enough people have flagged it, if the booru says so, until a moderator decides. Flags from new
    accounts don't count towards it, so a few fresh accounts can't hide what they like."""
    need = post.booru.flags_to_hide
    if not need or post.hidden:
        return
    counted = [f for f in open_on(db, post) if f.user is not None and not boorus.is_new(f.user)]
    if len({f.user_id for f in counted}) >= need:
        post.hidden = True
        boorus.log(db, post.booru, None, f"hid post {post.number} after {need} flag{'s' if need != 1 else ''}, until a moderator looks")


def resolve(db: Session, user: User, post: Post, keep: bool, note: str = "") -> int:
    """Close the post's open flags, removing the post or keeping it. Returns how many were closed."""
    boorus.must_moderate(db, user, post.booru)
    flags = open_on(db, post)
    if not flags:
        raise ServiceError("This post has no open flags.")
    if not keep:
        posts.remove(db, user, post, note or "Flagged: " + flags[0].reason)    # closes the flags too
        for flag in flags:
            flag.resolver_id = user.id
        db.commit()
        return len(flags)
    for flag in flags:
        flag.open, flag.outcome, flag.resolver_id, flag.resolved_at = False, "kept", user.id, utcnow()
    post.hidden = False
    db.commit()
    return len(flags)


def waiting(db: Session, booru_ids) -> list[Flag]:
    return list(db.scalars(select(Flag).join(Post, Flag.post_id == Post.id)
                           .where(Flag.open, Post.booru_id.in_(booru_ids)).order_by(Flag.id)))


def of_booru(db: Session, booru: Booru, shown_open: bool = True, limit: int = 100) -> list[Flag]:
    return list(db.scalars(select(Flag).join(Post, Flag.post_id == Post.id).where(Post.booru_id == booru.id, Flag.open == shown_open)
                           .order_by(Flag.id.desc()).limit(limit)))
