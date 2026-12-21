"""The list of banned pictures: those that can't be posted again, in one booru or anywhere on this server.

A picture is banned when a moderator removes a post and ticks the box, or here, from a copy of the file or its SHA-256.
Only the hash is kept, never the picture.
"""

from __future__ import annotations

import hashlib
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import boorus
from .errors import ServiceError
from .models import BannedFile, Booru, User
from .text import clean_text


def listed(db: Session, booru: Booru | None) -> list[BannedFile]:
    """A booru's bans, or with none given, every ban here, the newest first."""
    query = select(BannedFile).order_by(BannedFile.id.desc()).limit(500)
    return list(db.scalars(query.where(BannedFile.booru_id == booru.id) if booru is not None else query))


def _may(db: Session, user: User, booru: Booru | None) -> None:
    if booru is None:
        if not user.is_admin:
            raise ServiceError("Only admins can do that.", 403)
    else:
        boorus.must_moderate(db, user, booru)


def add(db: Session, user: User, booru: Booru | None, data: bytes | None = None, sha256: str = "", reason: str = "") -> BannedFile:
    """Ban a picture, from a copy of it or its SHA-256. Posts that already have it stay: remove those as usual."""
    _may(db, user, booru)
    if data:
        sha256 = hashlib.sha256(data).hexdigest()
    sha256 = sha256.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise ServiceError("Choose the picture, or give its SHA-256: 64 letters and digits.")
    existing = db.scalar(select(BannedFile).where(BannedFile.sha256 == sha256, BannedFile.booru_id == (booru.id if booru else None)
                                                  if booru else BannedFile.booru_id.is_(None)))
    if existing is not None:
        raise ServiceError("That picture is already banned.")
    row = BannedFile(sha256=sha256, booru_id=booru.id if booru else None, user_id=user.id, reason=clean_text(reason, 300))
    db.add(row)
    boorus.log(db, booru, user, f"banned a picture ({sha256[:12]}…)" + (f": {row.reason}" if row.reason else ""))
    db.commit()
    return row


def lift(db: Session, user: User, row: BannedFile) -> None:
    _may(db, user, row.booru if row.booru_id else None)
    boorus.log(db, row.booru, user, f"lifted the ban on a picture ({row.sha256[:12]}…)")
    db.delete(row)
    db.commit()
