"""Reports about posts. They go to the booru's moderators and to the server's admins."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from .errors import ServiceError
from .models import Booru, Comment, Post, Report, Role, User
from .text import clean_text

KINDS = {"illegal": "It's illegal, or sexualises a minor", "private": "It shows someone who didn't agree to it",
         "copyright": "It's mine, and may not be here", "rating": "The rating is too low",
         "rules": "It breaks this booru's rules", "other": "Something else"}


def add(db: Session, post: Post, kind: str, text: str, reporter: User | None, comment: Comment | None = None) -> Report:
    from .ap import outbound
    if kind not in KINDS:
        raise ServiceError("Say what's wrong with it.")
    text = clean_text(text, 2000)
    row = Report(post_id=post.id, comment_id=comment.id if comment else None, kind=kind, text=text,
                 reporter_id=reporter.id if reporter else None)
    db.add(row)
    if not post.booru.local:
        outbound.send_report(db, post, f"{KINDS[kind]}. {text}".strip())    # without saying who reported it
    db.commit()
    outbound.wake()
    return row


def waiting(db: Session, user: User) -> list[Report]:
    """The open reports this person can act on, the gravest first."""
    query = select(Report).join(Post, Report.post_id == Post.id).join(Booru, Post.booru_id == Booru.id).where(Report.open)
    if not user.is_admin:
        mine = select(Role.booru_id).where(Role.user_id == user.id, Role.role == "moderator")
        query = query.where(Booru.local, Booru.id.in_(mine))
    order = list(KINDS)
    return sorted(db.scalars(query), key=lambda r: (order.index(r.kind), r.id))


def close(db: Session, user: User, report: Report) -> None:
    if report not in waiting(db, user):
        raise ServiceError("Only moderators can do that.", 403)
    report.open = False
    db.commit()
