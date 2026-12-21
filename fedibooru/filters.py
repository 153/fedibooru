"""Words and links that the admin, or a booru's moderators, don't want.

Each list has one entry a line (commas work too). An entry matches as a whole word or phrase, in any case: "pills"
matches "Cheap PILLS!" but not "spills". A server's name, like spam.example, matches links to it. `*` stands for any
letters, as in "casino*".

- Blocked words are refused: by anyone here, from other servers, in uploads, tags, descriptions, comments, wiki pages,
  profiles and booru names.
- Held words make an upload or comment wait for a moderator instead, even from someone who's trusted. In wiki pages
  and profiles, which have no queue, they're refused too.

Moderators of the booru, and admins, aren't held to them.
"""

from __future__ import annotations

import re
from functools import lru_cache

from sqlalchemy.orm import Session

from .config import settings
from .errors import ServiceError
from .models import Booru, User


def entries(text: str) -> list[str]:
    return [e.strip() for e in re.split(r"[\n,]", text or "") if e.strip()]


@lru_cache(maxsize=64)
def _pattern(text: str) -> re.Pattern | None:
    parts = [r"\s+".join(r"\w*".join(re.escape(piece) for piece in word.split("*")) for word in e.split())
             for e in entries(text)]
    return re.compile(r"(?<![\w-])(?:" + "|".join(parts) + r")(?!\w)", re.I) if parts else None


def match(text: str, *texts: str) -> str | None:
    """The first entry of the list `text` found in any of `texts`, as written there."""
    pattern = _pattern(text or "")
    if pattern is None:
        return None
    for t in texts:
        if t and (found := pattern.search(t)):
            return found.group(0)
    return None


def _exempt(db: Session, user: User | None, booru: Booru | None) -> bool:
    from .boorus import moderates
    return user is not None and ((user.local and user.is_admin) or (booru is not None and moderates(db, user, booru)))


def found(text: str, *texts: str) -> set[str]:
    pattern = _pattern(text or "")
    return {m.lower() for t in texts if t and pattern for m in pattern.findall(t)}


def refuse(db: Session, user: User | None, booru: Booru | None, *texts: str, queue: bool = True, before: str = "") -> None:
    """Raise if a blocked word is there. `queue`: False where nothing can wait for a moderator, so held words are
    refused too. `before`: what an edit replaces; words already there don't stop it, only added ones."""
    if _exempt(db, user, booru):
        return
    lists = [settings.blocked_words, booru.blocked_words if booru is not None else ""]
    if not queue:
        lists.append(settings.held_words)
    for words in lists:
        if found(words, *texts) - found(words, before):
            raise ServiceError("That has a word or link that isn't allowed here.", 422)


def holds(db: Session, user: User | None, booru: Booru, *texts: str) -> bool:
    """Whether a held word is there, so it should wait for a moderator."""
    return not _exempt(db, user, booru) and match(settings.held_words, *texts) is not None
