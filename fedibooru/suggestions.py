"""Aliases and implications that members suggest. Others discuss them and vote; the votes advise, and a moderator
decides, since one bad alias can change thousands of posts. Only for boorus here, and for people with an account here."""

from __future__ import annotations

from sqlalchemy import case, delete, func, select
from sqlalchemy.orm import Session

from . import aliases, boorus, filters, ratelimit
from .errors import ServiceError
from .models import (Booru, Notice, Post, PostTag, SuggestionComment, SuggestionVote, Tag, TagSuggestion, User, utcnow)
from .text import clean_text

KINDS = {"alias": "Alias", "implication": "Implication"}
LONGEST = 2000
MOST_OPEN = 20                 # by one person, in one booru
MOST_COMMENTS = 500            # on one suggestion
PER_PAGE = 50


def _check(db: Session, user: User, booru: Booru) -> None:
    """Whether they may suggest, discuss and vote. There's no queue here, so newcomers have to be known first."""
    if not booru.local:
        raise ServiceError("Suggestions are only for boorus on this server.", 404)
    boorus.may_take_part(db, user, booru)
    if not boorus.heard(db, user, booru):
        raise ServiceError("Your posts and comments here still wait for a moderator. Once one has been approved, you can join in.", 403)


def may_join(db: Session, user: User | None, booru: Booru) -> bool:
    try:
        if user is None:
            return False
        _check(db, user, booru)
        return True
    except ServiceError:
        return False


def _check_text(db: Session, user: User, booru: Booru, text: str) -> str:
    text = clean_text(text, LONGEST)
    boorus.check_links(db, user, booru, text)
    filters.refuse(db, user, booru, text, queue=False)
    if wait := ratelimit.comments.wait((user.id,)):
        raise ServiceError(f"That's many in a short time. Try again in {ratelimit.minutes(wait)}.", 429, wait)
    return text


def add(db: Session, user: User, booru: Booru, kind: str, first: str, second: str, reason: str) -> TagSuggestion:
    _check(db, user, booru)
    boorus.may_upload(db, user, booru)                          # whoever can change tags
    if kind not in KINDS:
        raise ServiceError("Choose an alias or an implication.")
    first, second = (aliases.check_alias if kind == "alias" else aliases.check_implication)(db, booru, first, second)
    filters.refuse(db, user, booru, first.replace("_", " "), second.replace("_", " "), queue=False)
    reason = _check_text(db, user, booru, reason)
    if len(reason) < 3:
        raise ServiceError("Say why it would help.")
    if same := _open(db, booru, kind, first, second):
        raise ServiceError(f"That's been suggested already: see suggestion {same.id}. You can vote on it there.")
    mine = db.scalar(select(func.count()).select_from(TagSuggestion).where(
        TagSuggestion.booru_id == booru.id, TagSuggestion.user_id == user.id, TagSuggestion.status == "open")) or 0
    if mine >= MOST_OPEN:
        raise ServiceError(f"You have {mine} suggestions waiting here. Let the moderators get to those first.")
    ratelimit.comments.count((user.id,))
    row = TagSuggestion(booru_id=booru.id, user_id=user.id, kind=kind, first=first, second=second, reason=reason)
    db.add(row)
    db.commit()
    return row


def _open(db: Session, booru: Booru, kind: str, first: str, second: str) -> TagSuggestion | None:
    return db.scalar(select(TagSuggestion).where(
        TagSuggestion.booru_id == booru.id, TagSuggestion.kind == kind, TagSuggestion.first == first,
        TagSuggestion.second == second, TagSuggestion.status == "open"))


def get(db: Session, booru: Booru, suggestion_id: int) -> TagSuggestion:
    row = db.get(TagSuggestion, suggestion_id)
    if row is None or row.booru_id != booru.id:
        raise ServiceError("There's no such suggestion.", 404)
    return row


def listed(db: Session, booru: Booru, closed: bool = False, page: int = 1) -> tuple[list[TagSuggestion], int]:
    """Those that wait, oldest first, or those decided, newest first."""
    which = TagSuggestion.status != "open" if closed else TagSuggestion.status == "open"
    query = select(TagSuggestion).where(TagSuggestion.booru_id == booru.id, which)
    order = (TagSuggestion.decided_at.desc(), TagSuggestion.id.desc()) if closed else (TagSuggestion.id,)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    return list(db.scalars(query.order_by(*order).limit(PER_PAGE).offset(PER_PAGE * (page - 1)))), total


def about(db: Session, booru: Booru, tag: str) -> list[TagSuggestion]:
    """Open ones with this tag on either side."""
    return list(db.scalars(select(TagSuggestion).where(
        TagSuggestion.booru_id == booru.id, TagSuggestion.status == "open",
        (TagSuggestion.first == tag) | (TagSuggestion.second == tag)).order_by(TagSuggestion.id).limit(20)))


def count(db: Session, booru_ids) -> int:
    return db.scalar(select(func.count()).select_from(TagSuggestion).where(
        TagSuggestion.booru_id.in_(booru_ids), TagSuggestion.status == "open")) or 0


def tallies(db: Session, rows: list[TagSuggestion]) -> dict[int, tuple[int, int]]:
    """Votes for and against each."""
    found = db.execute(select(SuggestionVote.suggestion_id, func.sum(case((SuggestionVote.value == 1, 1), else_=0)),
                              func.sum(case((SuggestionVote.value == -1, 1), else_=0)))
                       .where(SuggestionVote.suggestion_id.in_([r.id for r in rows])).group_by(SuggestionVote.suggestion_id))
    votes = {i: (up, down) for i, up, down in found}
    return {r.id: votes.get(r.id, (0, 0)) for r in rows}


def would_change(db: Session, row: TagSuggestion) -> int:
    """How many posts approving it would change now."""
    def having(name: str):
        return select(PostTag.post_id).join(Tag, PostTag.tag_id == Tag.id).where(Tag.booru_id == row.booru_id, Tag.name == name)
    query = select(func.count()).select_from(Post).where(Post.id.in_(having(row.first)), Post.status != "removed")
    if row.kind == "implication":
        query = query.where(Post.id.not_in(having(row.second)))
    return db.scalar(query) or 0


def vote_of(db: Session, user: User | None, row: TagSuggestion) -> int:
    vote = db.get(SuggestionVote, (user.id, row.id)) if user is not None else None
    return vote.value if vote else 0


def _must_be_open(row: TagSuggestion) -> None:
    if row.status != "open":
        raise ServiceError("This suggestion has been decided already.")


def vote(db: Session, user: User, row: TagSuggestion, value: int) -> None:
    """1 for, -1 against, 0 to take a vote back."""
    if value not in (-1, 0, 1):
        raise ServiceError("A vote is for (1), against (-1) or none (0).")
    _check(db, user, row.booru)
    _must_be_open(row)
    if row.user_id == user.id:
        raise ServiceError("You can't vote on your own suggestion.")
    had = db.get(SuggestionVote, (user.id, row.id))
    if (had.value if had else 0) == value:
        return
    if wait := ratelimit.votes.wait((user.id,)):
        raise ServiceError(f"That's many votes in a short time. Try again in {ratelimit.minutes(wait)}.", 429, wait)
    ratelimit.votes.count((user.id,))
    if had is None:
        db.add(SuggestionVote(user_id=user.id, suggestion_id=row.id, value=value))
    elif value:
        had.value = value
    else:
        db.delete(had)
    db.commit()


def comments_on(db: Session, row: TagSuggestion) -> list[SuggestionComment]:
    return list(db.scalars(select(SuggestionComment).where(SuggestionComment.suggestion_id == row.id).order_by(SuggestionComment.id)))


def may_discuss(db: Session, user: User | None, row: TagSuggestion) -> bool:
    booru = row.booru
    if row.status != "open" or not may_join(db, user, booru):
        return False
    return boorus.moderates(db, user, booru) or not (booru.comments_paused or booru.comment_policy == "nobody")


def comment(db: Session, user: User, row: TagSuggestion, text: str) -> SuggestionComment:
    _check(db, user, row.booru)
    _must_be_open(row)
    if not may_discuss(db, user, row):
        raise ServiceError("Comments are turned off in this booru for now.", 403)
    text = _check_text(db, user, row.booru, text)
    if not text:
        raise ServiceError("Write something first.")
    if (db.scalar(select(func.count()).select_from(SuggestionComment).where(SuggestionComment.suggestion_id == row.id)) or 0) >= MOST_COMMENTS:
        raise ServiceError("This has as many comments as it can hold.")
    ratelimit.comments.count((user.id,))
    said = SuggestionComment(suggestion_id=row.id, user_id=user.id, text=text)
    db.add(said)
    db.commit()
    return said


def remove_comment(db: Session, user: User, row: TagSuggestion, comment_id: int) -> None:
    said = db.get(SuggestionComment, comment_id)
    if said is None or said.suggestion_id != row.id:
        raise ServiceError("There's no such comment.", 404)
    if said.user_id != user.id:
        boorus.must_moderate(db, user, row.booru)
        boorus.log(db, row.booru, user, f"removed a comment on suggestion {row.id}")
    db.delete(said)
    db.commit()


def _close(db: Session, row: TagSuggestion, status: str, by: User, note: str = "") -> None:
    """The caller commits. Whoever suggested it is told, unless they did it themselves."""
    row.status, row.decided_by_id, row.decided_at, row.note = status, by.id, utcnow(), note
    who = row.user
    if who is not None and who.id != by.id and who.local and not who.deleted:
        db.add(Notice(user_id=who.id, booru_id=row.booru_id, kind=f"suggestion_{status}", suggestion_id=row.id, reason=note))


def approve(db: Session, user: User, row: TagSuggestion, note: str = "") -> int:
    """Make the rule. Returns how many posts it changed. If it can't be made, nothing is."""
    boorus.must_moderate(db, user, row.booru)
    _must_be_open(row)
    make = aliases.add_alias if row.kind == "alias" else aliases.add_implication
    _close(db, row, "approved", user, clean_text(note, 500))      # saved together with the rule
    try:
        return make(db, user, row.booru, row.first, row.second)
    except ServiceError:
        db.rollback()
        raise


def decline(db: Session, user: User, row: TagSuggestion, note: str) -> None:
    boorus.must_moderate(db, user, row.booru)
    _must_be_open(row)
    note = clean_text(note, 500)
    if not note:
        raise ServiceError("Say why, so that whoever suggested it knows.")
    _close(db, row, "declined", user, note)
    boorus.log(db, row.booru, user, f"turned down the suggested {row.kind} “{row.first}” → “{row.second}” ({note})")
    db.commit()


def withdraw(db: Session, user: User, row: TagSuggestion) -> None:
    if row.user_id != user.id:
        raise ServiceError("Only whoever suggested it can take it back.", 403)
    _must_be_open(row)
    _close(db, row, "withdrawn", user)
    db.commit()


def made(db: Session, user: User, booru: Booru, kind: str, first: str, second: str) -> None:
    """A moderator made this rule themself: a suggestion that asked for it is approved."""
    try:
        first, second = aliases.check_names(first, second)
    except ServiceError:
        return
    if row := _open(db, booru, kind, first, second):
        _close(db, row, "approved", user)
        db.commit()


def clean_up(db: Session, user: User, who: User, booru: Booru | None) -> None:
    """Take back what a spammer suggested, said and voted. The caller commits."""
    here = select(TagSuggestion.id)
    here = here.where(TagSuggestion.booru_id == booru.id) if booru is not None else here
    for row in db.scalars(select(TagSuggestion).where(TagSuggestion.id.in_(here), TagSuggestion.user_id == who.id,
                                                      TagSuggestion.status == "open")).all():
        row.status, row.decided_by_id, row.decided_at, row.note, row.reason = "declined", user.id, utcnow(), "Cleaned up", ""
    for model in (SuggestionComment, SuggestionVote):
        db.execute(delete(model).where(model.user_id == who.id, model.suggestion_id.in_(here)).execution_options(synchronize_session=False))


def left_by(db: Session, who: User, booru: Booru | None) -> int:
    """How many suggestions, and comments and votes on them, clean_up would take back."""
    def scoped(query):
        return query.where(TagSuggestion.booru_id == booru.id) if booru is not None else query
    n = db.scalar(scoped(select(func.count()).select_from(TagSuggestion).where(TagSuggestion.user_id == who.id, TagSuggestion.status == "open"))) or 0
    for model in (SuggestionComment, SuggestionVote):
        n += db.scalar(scoped(select(func.count()).select_from(model).join(TagSuggestion, model.suggestion_id == TagSuggestion.id)
                              .where(model.user_id == who.id))) or 0
    return n
