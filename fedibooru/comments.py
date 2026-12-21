"""Comments on posts."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import boorus, filters, ratelimit, urls
from .config import settings
from .errors import ServiceError
from .models import Booru, Comment, Post, User
from .text import clean_text

MOST = 5000


def on(db: Session, post: Post, user: User | None) -> list[Comment]:
    """Those this person may see, oldest first."""
    rows = db.scalars(select(Comment).where(Comment.post_id == post.id, Comment.status.in_(("shown", "held", "sending")))
                      .order_by(Comment.published_at, Comment.id))
    moderator = boorus.moderates(db, user, post.booru)
    return [c for c in rows if c.status == "shown" or moderator or (user is not None and c.author_id == user.id)]


def check(db: Session, user: User, post: Post) -> None:
    boorus.may_take_part(db, user, post.booru)
    if post.status != "live":
        raise ServiceError("This post isn't open to comments.", 403)
    if post.booru.comment_policy == "nobody":
        raise ServiceError("Comments are turned off in this booru.", 403)
    if post.booru.comments_paused and not boorus.moderates(db, user, post.booru):
        raise ServiceError("Comments are paused in this booru for now." + (f" {post.booru.notice}" if post.booru.notice else ""), 503)


def write(db: Session, user: User, post: Post, text: str, reply_to: str | None = None) -> Comment:
    """By someone here."""
    from .ap import outbound
    text = clean_text(text, MOST)
    if not text:
        raise ServiceError("Write something first.")
    check(db, user, post)
    boorus.check_links(db, user, post.booru, text)
    filters.refuse(db, user, post.booru, text)
    new = boorus.is_new(user) and not boorus.moderates(db, user, post.booru)
    if wait := ratelimit.comments.wait((user.id,)) or (new and ratelimit.new_comments.wait((user.id,))):
        raise ServiceError(f"That's many comments in a short time. Try again in {ratelimit.minutes(wait)}.", 429, wait)
    ratelimit.comments.count((user.id,))
    if new:
        ratelimit.new_comments.count((user.id,))
    if reply_to and not db.scalar(select(Comment.id).where(Comment.ap_id == reply_to, Comment.post_id == post.id)):
        reply_to = None
    comment = Comment(ap_id=urls.new_comment(), post_id=post.id, author_id=user.id, text=text, reply_to=reply_to, status="sending")
    comment.post, comment.author = post, user
    db.add(comment)
    db.flush()
    if post.booru.local:
        settle(db, comment)
    else:
        outbound.send_comment(db, comment)
    db.commit()
    outbound.wake()
    return comment


def settle(db: Session, comment: Comment) -> None:
    """Show a new comment in a booru here, or have it wait. The caller commits."""
    from .ap import outbound
    if not boorus.heard(db, comment.author, comment.post.booru) or filters.holds(db, comment.author, comment.post.booru, comment.text):
        comment.status = "held"
        db.flush()
        return
    comment.status = "shown"
    db.flush()
    outbound.announce_comment(db, comment)


def approve(db: Session, user: User, comment: Comment) -> None:
    from .ap import outbound
    boorus.must_moderate(db, user, comment.post.booru)
    if comment.status != "held":
        raise ServiceError("This comment isn't waiting any more.")
    comment.status = "shown"
    db.flush()
    outbound.answer_comment(db, comment)
    outbound.announce_comment(db, comment)
    db.commit()
    outbound.wake()


def remove(db: Session, user: User, comment: Comment, quiet: bool = False) -> None:
    from .ap import outbound
    booru, own = comment.post.booru, comment.author_id == user.id
    if not own and not boorus.moderates(db, user, booru) and not user.is_admin:
        raise ServiceError("Only its author and this booru's moderators can do that.", 403)
    before = comment.status
    if before == "removed":
        return
    comment.status, comment.text = "removed", ""
    if booru.local:
        outbound.answer_comment(db, comment) if before == "held" else outbound.announce_comment_removal(db, comment)
        if not own and not quiet:
            boorus.log(db, booru, user, f"removed a comment on post {comment.post.number}")
    elif own:
        outbound.send_comment_removal(db, comment)
    db.commit()
    outbound.wake()


def recent(db: Session, booru: Booru, user: User | None, page: int = 1) -> tuple[list[Comment], int]:
    """The newest shown comments in a booru, on posts this person may see."""
    from . import search
    seen = search.build(db, search.parse(""), booru, user)
    if seen is None:
        return [], 0
    query = select(Comment).where(Comment.status == "shown", Comment.post_id.in_(seen.order_by(None)))
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    size = settings.comments_per_page
    rows = db.scalars(query.order_by(Comment.published_at.desc(), Comment.id.desc()).limit(size).offset(size * (page - 1)))
    return list(rows), total


def waiting(db: Session, booru: Booru) -> list[Comment]:
    return list(db.scalars(select(Comment).join(Post, Comment.post_id == Post.id).where(
        Post.booru_id == booru.id, Comment.status == "held").order_by(Comment.id)))
