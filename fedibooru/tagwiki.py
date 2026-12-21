"""Wiki pages about tags: what a tag means and when to use it, as on Danbooru. One page per tag in each booru here, with
every version kept. Whoever may tag posts may write them; an alias's page is its tag's."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import boorus, filters, ratelimit, tags
from .errors import ServiceError
from .models import Booru, PostTag, Tag, TagWiki, User
from .text import clean_text

MOST = 20_000


def name_of(db: Session, booru: Booru, text: str) -> str:
    """The tag a page is about: cleaned, with an alias followed."""
    name = tags.clean_name(text.split(":", 1)[-1] if text.split(":", 1)[0] in tags.PREFIXES else text)
    if not name:
        raise ServiceError("That isn't a tag.", 404)
    return tags.aliased(db, booru.id, [name]).get(name, name)


def page(db: Session, booru: Booru, name: str) -> TagWiki | None:
    return db.scalar(select(TagWiki).where(TagWiki.booru_id == booru.id, TagWiki.name == name).order_by(TagWiki.id.desc()).limit(1))


def history(db: Session, booru: Booru, name: str) -> list[TagWiki]:
    return list(db.scalars(select(TagWiki).where(TagWiki.booru_id == booru.id, TagWiki.name == name).order_by(TagWiki.id.desc())))


def write(db: Session, user: User, booru: Booru, name: str, text: str, note: str = "") -> bool:
    """Save a new version. False if nothing changed."""
    if not booru.local:
        raise ServiceError("Wiki pages are kept on the booru's own server.", 400)
    boorus.may_upload(db, user, booru)
    if len(text or "") > MOST:
        raise ServiceError(f"A wiki page can be up to {MOST:,} characters.")
    text = clean_text(text, MOST)
    now = page(db, booru, name)
    boorus.check_links(db, user, booru, text, before=now.text if now else "")
    filters.refuse(db, user, booru, text, queue=False, before=now.text if now else "")
    if (now.text if now else "") == text:
        return False
    if not boorus.moderates(db, user, booru):
        if wait := ratelimit.wiki_edits.wait((user.id,)):
            raise ServiceError(f"That's many wiki changes in a short time. Try again in {ratelimit.minutes(wait)}.", 429, wait)
        ratelimit.wiki_edits.count((user.id,))
    db.add(TagWiki(booru_id=booru.id, name=name, text=text, note=(note or "").strip()[:200], user_id=user.id))
    db.commit()
    return True


def related(db: Session, booru: Booru, names: list[str], limit: int = 20) -> list[tuple[str, str, int]]:
    """Tags most often found together with all of these, among their newest posts: (name, type, how many)."""
    ids = [i for i, in db.execute(select(Tag.id).where(Tag.booru_id == booru.id, Tag.name.in_(names)))]
    if not ids or len(ids) < len(set(names)):
        return []
    posts = select(PostTag.post_id).where(PostTag.tag_id == ids[0])
    for other in ids[1:]:
        posts = posts.where(PostTag.post_id.in_(select(PostTag.post_id).where(PostTag.tag_id == other)))
    sample = posts.order_by(PostTag.sort.desc()).limit(500)               # enough to tell, fast on big tags
    rows = db.execute(select(Tag.name, Tag.type, func.count().label("n")).join(PostTag, PostTag.tag_id == Tag.id)
                      .where(PostTag.post_id.in_(sample), Tag.id.not_in(ids), Tag.name != tags.UNTAGGED, Tag.count > 0)
                      .group_by(Tag.id).order_by(func.count().desc(), Tag.name).limit(limit)).all()
    return [(n, t, c) for n, t, c in rows]
