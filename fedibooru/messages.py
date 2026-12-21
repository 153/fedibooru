"""Direct messages: between two people, here or anywhere in the fediverse.

To other software, a message is a Note addressed only to its recipient, with a Mention of them: the form Mastodon
sends and shows as a private mention. One from elsewhere is taken as a message when it's addressed to someone here,
isn't public, and isn't an answer to a post or comment here.

Messages aren't encrypted. This server's admins could read them, as on other fediverse servers; the messages page says
so. They see one only when its recipient reports it.

People choose who may write to them: anyone, only people on this server, or nobody. They can block someone, which
stops that person's messages without telling them.
"""

from __future__ import annotations

import html
from datetime import datetime

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from . import boorus, ratelimit, urls
from .config import settings
from .errors import ServiceError
from .filters import refuse
from .models import Message, PersonBlock, User, utcnow
from .text import clean_text

LONGEST = 5000
FROM = {"everyone": "Anyone", "local": "Only people on this server", "nobody": "Nobody"}


def blocks(db: Session, user: User, other: User) -> bool:
    return db.get(PersonBlock, (user.id, other.id)) is not None


def may_send(db: Session, sender: User, recipient: User, quiet: bool = False) -> bool:
    """Whether `sender` may write to `recipient`. Raises why not, unless `quiet`."""
    def no(why: str, status: int = 403) -> bool:
        if quiet:
            return False
        raise ServiceError(why, status)
    if sender.suspended or sender.deleted:
        return no("This account is suspended.")
    if recipient.id == sender.id:
        return no("That's you.", 400)
    if recipient.deleted or recipient.is_bot or (recipient.local and recipient.suspended):
        return no("They can't get messages.")
    if settings.read_only and not sender.is_admin and sender.local:
        return no(boorus.read_only_message(), 503)
    if recipient.local:
        wrote_first = db.scalar(select(Message.id).where(Message.sender_id == recipient.id, Message.recipient_id == sender.id).limit(1))
        if not wrote_first and (recipient.messages_from == "nobody" or (recipient.messages_from == "local" and not sender.local)):
            return no("They don't take messages" + (" from people on other servers." if recipient.messages_from == "local" else "."))
        if blocks(db, recipient, sender):
            return no("They don't take messages from you.")
    elif not recipient.inbox:
        return no("Their server can't be reached.")
    return True


def _thread_last(db: Session, a: User, b: User) -> str | None:
    return db.scalar(select(Message.ap_id).where(or_((Message.sender_id == a.id) & (Message.recipient_id == b.id),
                                                     (Message.sender_id == b.id) & (Message.recipient_id == a.id)))
                     .order_by(Message.id.desc()).limit(1))


def send(db: Session, sender: User, recipient: User, text: str) -> Message:
    from .ap import outbound
    may_send(db, sender, recipient)
    text = clean_text(text, LONGEST)
    if not text:
        raise ServiceError("Write something first.")
    if blocks(db, sender, recipient):
        raise ServiceError("You've blocked them. Unblock them first.")
    boorus.check_links(db, sender, None, text)
    refuse(db, sender, None, text, queue=False)
    new = boorus.is_new(sender)
    if wait := ratelimit.messages.wait((sender.id,)) or (new and ratelimit.new_messages.wait((sender.id,))):
        raise ServiceError(f"That's many messages in a short time. Try again in {ratelimit.minutes(wait)}.", 429, wait)
    ratelimit.messages.count((sender.id,))
    if new:
        ratelimit.new_messages.count((sender.id,))
    message = Message(ap_id=urls.new_message(), sender_id=sender.id, recipient_id=recipient.id, text=text,
                      in_reply_to=_thread_last(db, sender, recipient))
    message.sender, message.recipient = sender, recipient
    db.add(message)
    db.flush()
    if not recipient.local:
        outbound.send_message(db, message)
    db.commit()
    outbound.wake()
    return message


def receive(db: Session, obj: dict, sender: User, recipients: list[User], text: str, published: datetime | None) -> int:
    """A message from elsewhere, to people here. Returns how many took it."""
    taken = 0
    for recipient in recipients:
        if not may_send(db, sender, recipient, quiet=True):
            continue
        try:
            refuse(db, sender, None, text, queue=False)
        except ServiceError:
            return 0
        if db.scalar(select(Message.id).where(Message.ap_id == obj["id"], Message.recipient_id == recipient.id)):
            continue
        if not ratelimit.messages.allow((sender.id,)):
            return taken
        reply = obj.get("inReplyTo")
        db.add(Message(ap_id=obj["id"], sender_id=sender.id, recipient_id=recipient.id, text=text,
                       in_reply_to=reply if isinstance(reply, str) else None,
                       created_at=min(published, utcnow()) if published else utcnow()))
        taken += 1
    db.flush()
    return taken


def unsend(db: Session, user: User, message: Message) -> None:
    """The sender takes it back: gone for everyone it was sent to."""
    from .ap import outbound
    if message.sender_id != user.id:
        raise ServiceError("Only who sent it can take it back.", 403)
    copies = db.scalars(select(Message).where(Message.ap_id == message.ap_id, Message.sender_id == user.id)).all()
    for copy in copies:
        if not copy.recipient.local:
            outbound.send_message_removal(db, copy)
    db.execute(delete(Message).where(Message.ap_id == message.ap_id, Message.sender_id == user.id))
    db.commit()
    outbound.wake()


def hide(db: Session, user: User, message: Message) -> None:
    """Take a message out of your own list."""
    if message.recipient_id == user.id:
        message.recipient_gone = True
    elif message.sender_id == user.id:
        message.sender_gone = True
    else:
        raise ServiceError("That isn't one of your messages.", 403)
    db.commit()


def removed_elsewhere(db: Session, ap_id: str, sender: User) -> bool:
    """Says whether it was a message."""
    gone = db.execute(delete(Message).where(Message.ap_id == ap_id, Message.sender_id == sender.id, Message.reported.is_(None))).rowcount
    for kept in db.scalars(select(Message).where(Message.ap_id == ap_id, Message.sender_id == sender.id)):
        kept.recipient_gone = True                   # reported: the admins keep it to look at
        gone += 1
    return bool(gone)


def report(db: Session, user: User, message: Message, reason: str, forward: bool = False) -> None:
    from .ap import outbound
    if message.recipient_id != user.id:
        raise ServiceError("Only messages sent to you can be reported.", 403)
    message.reported = clean_text(reason, 1000) or "No reason given."
    message.reported_at = utcnow()
    if forward and not message.sender.local:
        outbound.send_message_report(db, message)
    db.commit()
    outbound.wake()


def dismiss_report(db: Session, admin: User, message: Message) -> None:
    if not admin.is_admin:
        raise ServiceError("Only admins can do that.", 403)
    message.reported_at = None
    db.commit()


def reported(db: Session) -> list[Message]:
    return list(db.scalars(select(Message).where(Message.reported_at.is_not(None)).order_by(Message.reported_at.desc()).limit(200)))


# ---- reading ------------------------------------------------------------------------------------------------------


def _mine(user: User):
    return or_((Message.recipient_id == user.id) & Message.recipient_gone.is_(False),
               (Message.sender_id == user.id) & Message.sender_gone.is_(False))


def unread(db: Session, user: User) -> int:
    """Messages not yet read, and word from moderators."""
    from . import notices
    return (db.scalar(select(func.count()).select_from(Message).where(
        Message.recipient_id == user.id, Message.read_at.is_(None), Message.recipient_gone.is_(False))) or 0) + notices.unread(db, user)


def conversations(db: Session, user: User) -> list[tuple[User, Message, int]]:
    """Each person they've written with: the last message, and how many of theirs are unread. The newest first."""
    seen: dict[int, list] = {}
    for m in db.scalars(select(Message).where(_mine(user)).order_by(Message.id.desc()).limit(2000)):
        other = m.recipient if m.sender_id == user.id else m.sender
        row = seen.setdefault(other.id, [other, m, 0])
        if m.recipient_id == user.id and m.read_at is None:
            row[2] += 1
    return [tuple(r) for r in seen.values()]


def thread(db: Session, user: User, other: User, mark_read: bool = True) -> list[Message]:
    rows = list(db.scalars(select(Message).where(_mine(user), or_(
        (Message.sender_id == user.id) & (Message.recipient_id == other.id),
        (Message.sender_id == other.id) & (Message.recipient_id == user.id))).order_by(Message.id.desc()).limit(300)))
    if mark_read:
        now = utcnow()
        for m in rows:
            if m.recipient_id == user.id and m.read_at is None:
                m.read_at = now
        db.commit()
    return rows[::-1]


# ---- blocking -----------------------------------------------------------------------------------------------------


def block(db: Session, user: User, other: User) -> None:
    if other.id == user.id:
        raise ServiceError("That's you.")
    if not blocks(db, user, other):
        db.add(PersonBlock(user_id=user.id, blocked_id=other.id))
    for m in db.scalars(select(Message).where(Message.recipient_id == user.id, Message.sender_id == other.id)):
        m.read_at = m.read_at or utcnow()
    db.commit()


def unblock(db: Session, user: User, other: User) -> None:
    db.execute(delete(PersonBlock).where(PersonBlock.user_id == user.id, PersonBlock.blocked_id == other.id))
    db.commit()


def blocked(db: Session, user: User) -> list[PersonBlock]:
    return list(db.scalars(select(PersonBlock).where(PersonBlock.user_id == user.id).order_by(PersonBlock.created_at.desc())))


def set_from(db: Session, user: User, who: str) -> None:
    if who not in FROM:
        raise ServiceError("That isn't one of the choices.")
    user.messages_from = who
    db.commit()


def as_html(message: Message) -> str:
    """For other software: a mention of the recipient, then the text."""
    r = message.recipient
    mention = f'<span class="h-card"><a href="{html.escape(r.url or r.ap_id)}" class="u-url mention">@<span>{html.escape(r.username)}</span></a></span>'
    paragraphs = "".join(f"<p>{html.escape(p).replace(chr(10), '<br>')}</p>" for p in message.text.split("\n\n"))
    return f"<p>{mention}</p>{paragraphs}"
