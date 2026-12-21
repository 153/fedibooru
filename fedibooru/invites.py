"""Invite links: a way in while sign-ups are closed. Admins can always make them; with the setting
invites_from_members, so can anyone whose account is no longer new, a few at a time. Each new account remembers whose
invite it used, so that a wave of spam through one person's links can be traced and cleaned up.
"""

from __future__ import annotations

import secrets
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .config import settings
from .errors import ServiceError
from .models import Invite, User, utcnow

MEMBERS_OPEN = 5                  # unused invites one person without admin rights may have at once
MOST_USES = 1000


def may_invite(user: User | None) -> bool:
    from .boorus import is_new
    if user is None or not user.local or user.suspended or user.deleted:
        return False
    return user.is_admin or (settings.invites_from_members and not is_new(user) and not settings.read_only)


def usable(invite: Invite | None) -> bool:
    return (invite is not None and not invite.revoked and invite.used < invite.max_uses
            and (invite.expires_at is None or invite.expires_at > utcnow()) and may_invite(invite.user))


def find(db: Session, code: str) -> Invite | None:
    if not code or len(code) > 64:
        return None
    invite = db.scalar(select(Invite).where(Invite.code == code))
    return invite if usable(invite) else None


def make(db: Session, user: User, uses: int = 1, days: int = 7) -> Invite:
    if not may_invite(user):
        raise ServiceError("You can't invite people at the moment.", 403)
    if not user.is_admin:
        uses, days = 1, min(max(days, 1), 30)
        open_ = db.scalar(select(func.count()).select_from(Invite).where(
            Invite.user_id == user.id, Invite.revoked.is_(False), Invite.used < Invite.max_uses,
            (Invite.expires_at.is_(None)) | (Invite.expires_at > utcnow()))) or 0
        if open_ >= MEMBERS_OPEN:
            raise ServiceError(f"You have {MEMBERS_OPEN} invites nobody has used yet. Wait for those, or take one back.")
    if not 1 <= uses <= MOST_USES:
        raise ServiceError(f"An invite can be used 1 to {MOST_USES:,} times.")
    invite = Invite(code=secrets.token_urlsafe(12), user_id=user.id, max_uses=uses,
                    expires_at=utcnow() + timedelta(days=days) if days > 0 else None)
    db.add(invite)
    if user.is_admin:
        from .boorus import log
        log(db, None, user, f"made an invite link for {uses} {'person' if uses == 1 else 'people'}")
    db.commit()
    return invite


def use(db: Session, invite: Invite) -> bool:
    """Count one use, if there's one left. The caller commits."""
    return bool(db.execute(update(Invite).where(Invite.id == invite.id, Invite.used < Invite.max_uses, Invite.revoked.is_(False))
                           .values(used=Invite.used + 1).execution_options(synchronize_session=False)).rowcount)


def revoke(db: Session, user: User, invite: Invite) -> None:
    if invite.user_id != user.id and not user.is_admin:
        raise ServiceError("That isn't your invite.", 403)
    invite.revoked = True
    db.commit()


def of(db: Session, user: User, everyone: bool = False) -> list[Invite]:
    query = select(Invite).order_by(Invite.id.desc()).limit(200)
    return list(db.scalars(query if everyone else query.where(Invite.user_id == user.id)))


def joined(db: Session, invite_ids: list[int]) -> dict[int, list[User]]:
    out: dict[int, list[User]] = {}
    for person in db.scalars(select(User).where(User.invite_id.in_(invite_ids)).order_by(User.id)):
        out.setdefault(person.invite_id, []).append(person)
    return out
