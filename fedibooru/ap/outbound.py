"""Sending activities. These queue messages in the caller's transaction; call wake() after committing."""

from __future__ import annotations

import json
from typing import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import urls
from ..models import Booru, Comment, Delivery, Follow, Post, Proposal, User, utcnow
from . import PUBLIC, iso, serialize


def wake() -> None:
    from .worker import worker
    worker.wake()


def enqueue(db: Session, activity: dict, signer: str, inboxes: Iterable[str | None]) -> None:
    """`signer`: the id of the person or booru here that it's from, or of the server itself."""
    from .remote import is_blocked
    payload = json.dumps(serialize.with_context(activity))
    for inbox in dict.fromkeys(i for i in inboxes if i):
        if not urls.is_local(inbox) and not is_blocked(db, inbox):
            db.add(Delivery(inbox=inbox, payload=payload, signer=signer))


def _activity(kind: str, actor: str, to: list[str], obj, **more) -> dict:
    return {"id": urls.new_activity(kind.lower()), "type": kind, "actor": actor, "to": to, "object": obj, **more}


# ---- from people here --------------------------------------------------------------------------


def send_proposal(db: Session, row: Proposal) -> None:
    """Also used to send it again: the id stays the same, so it can't be done twice."""
    from ..config import settings
    from datetime import timedelta
    row.tries += 1
    row.next_at = utcnow() + timedelta(seconds=min(settings.resend_after * 2 ** (row.tries - 1), 24 * 3600))
    enqueue(db, {"id": row.ap_id, "type": "Offer", "actor": row.author.ap_id, "to": [row.booru.ap_id], "target": row.booru.ap_id,
                 "published": iso(row.created_at or utcnow()), "object": json.loads(row.body)}, row.author.ap_id, [row.booru.inbox])


def _create_comment(comment: Comment) -> dict:
    note = serialize.comment_object(comment)
    return {"id": f"{comment.ap_id}#create", "type": "Create", "actor": comment.author.ap_id, "to": note["to"], "cc": note["cc"],
            "audience": note["audience"], "published": note["published"], "object": note}


def send_comment(db: Session, comment: Comment) -> None:
    enqueue(db, _create_comment(comment), comment.author.ap_id, [comment.post.booru.inbox])


def send_comment_removal(db: Session, comment: Comment) -> None:
    booru = comment.post.booru
    enqueue(db, _activity("Delete", comment.author.ap_id, [booru.ap_id, PUBLIC], comment.ap_id), comment.author.ap_id, [booru.inbox])


def send_removal(db: Session, user: User, post: Post) -> None:
    """Ask for a post someone here uploaded elsewhere to be removed."""
    enqueue(db, _activity("Delete", user.ap_id, [post.booru.ap_id, PUBLIC], post.ap_id), user.ap_id, [post.booru.inbox])


def send_like(db: Session, user: User, post: Post, activity_id: str | None, undo: bool = False) -> None:
    like = {"id": activity_id, "type": "Like", "actor": user.ap_id, "to": [post.booru.ap_id], "object": post.ap_id}
    enqueue(db, _activity("Undo", user.ap_id, like["to"], like) if undo else like, user.ap_id, [post.booru.inbox])


def send_vote(db: Session, user: User, booru: Booru, about: str, value: int) -> None:
    """On a post or a comment, by its id. 1, -1, or 0 to take a vote back. The whole vote each time, so only the newest counts."""
    vote = {"id": urls.new_activity("vote"), "type": "BooruVote", "actor": user.ap_id, "to": [booru.ap_id],
            "object": about, "vote": value, "published": iso(utcnow())}
    enqueue(db, vote, user.ap_id, [booru.inbox])


def send_follow(db: Session, user: User, booru: Booru, activity_id: str | None, undo: bool = False) -> None:
    follow = {"id": activity_id, "type": "Follow", "actor": user.ap_id, "to": [booru.ap_id], "object": booru.ap_id}
    enqueue(db, _activity("Undo", user.ap_id, follow["to"], follow) if undo else follow, user.ap_id, [booru.inbox])


def announce_account_deletion(db: Session, user: User) -> None:
    """Tell every server we know: any of them may hold this person's name."""
    inboxes = set(db.scalars(select(User.shared_inbox).where(User.local.is_(False), User.shared_inbox.is_not(None))))
    inboxes |= set(db.scalars(select(Booru.shared_inbox).where(Booru.local.is_(False), Booru.shared_inbox.is_not(None))))
    enqueue(db, _activity("Delete", user.ap_id, [PUBLIC], user.ap_id), user.ap_id, sorted(inboxes))


def send_report(db: Session, post: Post, text: str) -> None:
    """From the server itself, so that nobody has to fear for having reported something."""
    actor = urls.instance_actor()
    enqueue(db, _activity("Flag", actor, [post.booru.ap_id], [post.booru.ap_id, post.ap_id], content=text), actor,
            [post.booru.shared_inbox or post.booru.inbox])


# ---- direct messages ---------------------------------------------------------------------------


def message_object(message) -> dict:
    from ..messages import as_html
    r = message.recipient
    return {"id": message.ap_id, "type": "Note", "attributedTo": message.sender.ap_id, "to": [r.ap_id], "cc": [],
            "content": as_html(message), "source": {"content": message.text, "mediaType": "text/plain"},
            "published": iso(message.created_at), "inReplyTo": message.in_reply_to,
            "tag": [{"type": "Mention", "href": r.ap_id, "name": f"@{r.username}@{r.domain}"}], "directMessage": True}


def send_message(db: Session, message) -> None:
    """Only to the recipient's own inbox: a shared one would do, but their own keeps it between the two servers' people."""
    sender, recipient = message.sender, message.recipient
    enqueue(db, _activity("Create", sender.ap_id, [recipient.ap_id], message_object(message), cc=[],
                          published=iso(message.created_at)), sender.ap_id, [recipient.inbox or recipient.shared_inbox])


def send_message_removal(db: Session, message) -> None:
    sender, recipient = message.sender, message.recipient
    enqueue(db, _activity("Delete", sender.ap_id, [recipient.ap_id], {"id": message.ap_id, "type": "Tombstone"}),
            sender.ap_id, [recipient.inbox or recipient.shared_inbox])


def send_message_report(db: Session, message) -> None:
    """From the server itself, as for posts, so that the person who reported it isn't named."""
    actor = urls.instance_actor()
    sender = message.sender
    enqueue(db, _activity("Flag", actor, [sender.ap_id], [sender.ap_id, message.ap_id], content=message.reported or ""), actor,
            [sender.shared_inbox or sender.inbox])


# ---- from boorus here --------------------------------------------------------------------------


def answer(db: Session, row: Proposal) -> None:
    """Accept, hold or refuse a proposal from another server."""
    booru = row.booru
    if row.status == "accepted":
        activity = _activity("Accept", booru.ap_id, [row.author.ap_id], row.ap_id, result=serialize.post_object(db, row.post))
    elif row.status == "held":
        activity = _activity("TentativeAccept", booru.ap_id, [row.author.ap_id], row.ap_id)
    else:
        activity = _activity("Reject", booru.ap_id, [row.author.ap_id], row.ap_id, summary=row.note)
    row.answer = json.dumps(activity)
    repeat_answer(db, row)


def repeat_answer(db: Session, row: Proposal) -> None:
    if row.answer:
        enqueue(db, json.loads(row.answer), row.booru.ap_id, [row.author.inbox])


def answer_comment(db: Session, comment: Comment) -> None:
    """Say what became of a comment from another server. Also used to say it again."""
    if comment.author is None or comment.author.local:
        return
    kind = {"shown": "Accept", "held": "TentativeAccept"}.get(comment.status, "Reject")
    booru = comment.post.booru
    enqueue(db, _activity(kind, booru.ap_id, [comment.author.ap_id], f"{comment.ap_id}#create"), booru.ap_id, [comment.author.inbox])


def refuse_comment(db: Session, booru: Booru, author: User, create_id: str, why: str) -> None:
    enqueue(db, _activity("Reject", booru.ap_id, [author.ap_id], create_id, summary=why), booru.ap_id, [author.inbox])


def accept_follow(db: Session, booru: Booru, user: User, follow: dict) -> None:
    enqueue(db, _activity("Accept", booru.ap_id, [user.ap_id], follow), booru.ap_id, [user.inbox])


def _followers(db: Session, booru: Booru) -> list[str | None]:
    rows = db.execute(select(User.shared_inbox, User.inbox).join(Follow, Follow.user_id == User.id)
                      .where(Follow.booru_id == booru.id, Follow.accepted, User.local.is_(False)))
    return [shared or own for shared, own in rows]


def _announce(db: Session, booru: Booru, obj, inboxes: list[str | None]) -> None:
    enqueue(db, _activity("Announce", booru.ap_id, [PUBLIC], obj, cc=[booru.followers_url], published=iso(utcnow())),
            booru.ap_id, inboxes)


def announce_post(db: Session, post: Post, created: bool = False) -> None:
    if not (inboxes := _followers(db, post.booru)):
        return
    note = serialize.post_object(db, post)
    actor = note["attributedTo"]
    _announce(db, post.booru, _activity("Create" if created else "Update", actor, note["to"], note, cc=note["cc"]), inboxes)
    if created:
        _announce(db, post.booru, post.ap_id, inboxes)              # Mastodon only understands this plainer form


def announce_removal(db: Session, post: Post) -> None:
    """Also told to the uploader's server, which may not follow the booru."""
    inboxes = _followers(db, post.booru)
    if post.uploader is not None and not post.uploader.local:
        inboxes.append(post.uploader.shared_inbox or post.uploader.inbox)
    actor = serialize.credited(db, post).ap_id
    removal = _activity("Delete", actor, [PUBLIC], {"id": post.ap_id, "type": "Tombstone"})
    _announce(db, post.booru, removal, inboxes)
    enqueue(db, removal, actor, inboxes)                            # and for Mastodon, from the post's author


def announce_comment(db: Session, comment: Comment) -> None:
    _announce(db, comment.post.booru, _create_comment(comment), _followers(db, comment.post.booru))


def announce_comment_removal(db: Session, comment: Comment) -> None:
    booru, author = comment.post.booru, comment.author
    inboxes = _followers(db, booru)
    if author is not None and not author.local:
        inboxes.append(author.shared_inbox or author.inbox)
    _announce(db, booru, _activity("Delete", booru.ap_id, [PUBLIC], comment.ap_id), inboxes)


def announce_booru(db: Session, booru: Booru) -> None:
    """Its details changed, or it was deleted."""
    activity = (_activity("Delete", booru.ap_id, [PUBLIC], booru.ap_id) if booru.deleted
                else _activity("Update", booru.ap_id, [PUBLIC], serialize.booru_actor(booru)))
    enqueue(db, activity, booru.ap_id, _followers(db, booru))
