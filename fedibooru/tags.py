"""Tags: how they're written, and putting them on posts."""

from __future__ import annotations

import re
import unicodedata

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import DEFAULTS, settings
from .errors import ServiceError
from .models import Booru, Post, PostTag, Tag, TagAlias, TagImplication

TYPES = ("artist", "character", "series", "general", "meta")          # in the order they're listed
PREFIXES = {**{t: t for t in TYPES}, "copyright": "series", "species": "general"}
# These mean something in a search, so a tag that starts like this could never be found.
SEARCH_WORDS = ("rating", "user", "source", "score", "width", "height", "id", "order", "fav", "date", "size", "file", "pool",
                "parent", "child", "md5", "sha256", "status", "favcount",
                "upvotes", "downvotes")
# What these stand for is forbidden on every booru (DESIGN.md, section 6). The list is a setting, forbidden_tags; admins
# can change it on the admin page. This is what it starts as.
DEFAULT_FORBIDDEN = tuple(DEFAULTS["forbidden_tags"].split())
MAX_LENGTH = 100
UNTAGGED = "tagme"


def clean_name(text: str) -> str:
    """A tag as it's kept, or "" if nothing's left of it."""
    text = unicodedata.normalize("NFKC", text).strip().lower()
    text = "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Co", "Cn"))
    text = re.sub(r"[\s_]+", "_", text).replace("*", "").replace(",", "")
    return text.lstrip("-~_").rstrip("_")[:MAX_LENGTH]


def parse(text: str) -> dict[str, str | None]:
    """The tags someone typed, and the type of those that were given one, as in artist:name."""
    found: dict[str, str | None] = {}
    for word in re.split(r"[\s,]+", text or ""):
        prefix, colon, rest = word.partition(":")
        kind = PREFIXES.get(prefix.lower()) if colon and rest else None
        name = clean_name(rest if kind else word)
        if not name:
            continue
        if ":" in name and name.split(":", 1)[0] in SEARCH_WORDS:
            raise ServiceError(f"“{name}” can't be a tag, because it means something else in a search.")
        found[name] = kind or found.get(name)
    check(found)
    return found


def forbidden() -> frozenset[str]:
    """The tags that can't be used here, as the admins have set them."""
    return frozenset(clean_name(t) for t in settings.forbidden_tags.split()) - {""}


def check(names) -> None:
    if bad := forbidden().intersection(names):
        raise ServiceError(f"“{sorted(bad)[0]}” is forbidden here, and so is what it stands for.", 403)
    if len(names) > settings.max_tags:
        raise ServiceError(f"A post can have up to {settings.max_tags} tags.")


def of(db: Session, post: Post) -> list[Tag]:
    rows = db.scalars(select(Tag).join(PostTag, PostTag.tag_id == Tag.id).where(PostTag.post_id == post.id).order_by(Tag.name))
    return sorted(rows, key=lambda t: TYPES.index(t.type))


def names_of(db: Session, post: Post) -> list[str]:
    return [t.name for t in of(db, post)]


def typed(tags: list[Tag]) -> str:
    """As someone would type them."""
    return " ".join(t.name if t.type == "general" else f"{t.type}:{t.name}" for t in tags)


def aliased(db: Session, booru_id: int, names) -> dict[str, str]:
    """old name: new name, for those of these names that are aliases in this booru."""
    names = list(names)
    if not names:
        return {}
    return dict(db.execute(select(TagAlias.old_name, TagAlias.new_name)
                           .where(TagAlias.booru_id == booru_id, TagAlias.old_name.in_(names))).all())


def implied(db: Session, booru_id: int, names) -> set[str]:
    """Every tag these imply in this booru, however many steps away, besides themselves."""
    seen, todo = set(names), list(names)
    while todo:
        found = set(db.scalars(select(TagImplication.implies).where(TagImplication.booru_id == booru_id,
                                                                     TagImplication.name.in_(todo)))) - seen
        seen |= found
        todo = list(found)
    return seen - set(names)


def resolve(db: Session, booru_id: int, names: dict[str, str | None], has=()) -> dict[str, str | None]:
    """The tags to add: aliases followed, and what they and `has`, the post's other tags, imply."""
    alias = aliased(db, booru_id, names)
    out: dict[str, str | None] = {}
    for name, kind in names.items():
        out[alias.get(name, name)] = kind or out.get(alias.get(name, name))
    for name in implied(db, booru_id, {*out, *has}):
        out.setdefault(name, None)
    return out


def put(db: Session, post: Post, names: dict[str, str | None], retype: bool) -> list[str]:
    """Add tags to a post. `retype`: whether types that are already set may be changed. Returns the new ones.
    In a booru here, aliases are followed and implied tags added."""
    if db.get(Booru, post.booru_id).local:                         # even with nothing new: something may imply what's gone
        names = resolve(db, post.booru_id, names, names_of(db, post))
    if not names:
        return []
    known = {t.name: t for t in db.scalars(select(Tag).where(Tag.booru_id == post.booru_id, Tag.name.in_(names)))}
    has = set(db.scalars(select(PostTag.tag_id).where(PostTag.post_id == post.id)))
    added = []
    for name, kind in names.items():
        tag = known.get(name)
        if tag is None:
            tag = Tag(booru_id=post.booru_id, name=name, type=kind or ("meta" if name == UNTAGGED else "general"), count=0)
            db.add(tag)
            db.flush()
        elif kind and kind != tag.type and (retype or tag.type == "general"):
            tag.type = kind
        if tag.id not in has:
            db.add(PostTag(post_id=post.id, tag_id=tag.id, sort=post.sort))
            added.append(name)
            if post.status == "live":
                tag.count = Tag.count + 1
    db.flush()
    return added


def take(db: Session, post: Post, names, follow: bool = True) -> list[str]:
    """Remove tags from a post. Returns those that were there. Taking off an alias takes off what it stands for,
    unless `follow` is False."""
    names = list(names)
    if follow:
        names += aliased(db, post.booru_id, names).values()
    gone = []
    for row, tag in db.execute(select(PostTag, Tag).join(Tag, PostTag.tag_id == Tag.id)
                               .where(PostTag.post_id == post.id, Tag.name.in_(list(names)))).all():
        db.delete(row)
        gone.append(tag.name)
        if post.status == "live":
            tag.count = func.max(Tag.count - 1, 0)
    db.flush()
    return gone


def count(db: Session, post: Post, by: int) -> None:
    """The post went live (1) or stopped being so (-1)."""
    ids = select(PostTag.tag_id).where(PostTag.post_id == post.id)
    db.execute(Tag.__table__.update().where(Tag.id.in_(ids)).values(count=func.max(Tag.count + by, 0)))
    db.expire_all()


def suggest(db: Session, booru: Booru | None, text: str, limit: int = 10) -> list[dict]:
    """Tags that start like this, or have a word in them that does. The most used first."""
    text = clean_name(text)
    if not text:
        return []
    like = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    query = select(Tag.name, func.min(Tag.type), func.sum(Tag.count).label("n")).where(
        Tag.count > 0, Tag.name.like(f"{like}%", escape="\\") | Tag.name.like(f"%\\_{like}%", escape="\\"))
    if booru is not None:
        query = query.where(Tag.booru_id == booru.id)
    else:
        query = query.where(Tag.booru_id.in_(select(Booru.id).where(Booru.deleted.is_(False), Booru.listed)))
    found = [{"name": n, "type": t, "count": c}
             for n, t, c in db.execute(query.group_by(Tag.name).order_by(func.sum(Tag.count).desc(), Tag.name).limit(limit))]
    # Aliases that start like this, shown as old → new. Choosing one puts in the new name.
    aliases = select(TagAlias.old_name, Tag.name, func.min(Tag.type), func.sum(Tag.count)).join(
        Tag, (Tag.booru_id == TagAlias.booru_id) & (Tag.name == TagAlias.new_name)).where(
        Tag.count > 0, TagAlias.old_name.like(f"{like}%", escape="\\"))
    aliases = aliases.where(TagAlias.booru_id == booru.id) if booru is not None else aliases.where(
        TagAlias.booru_id.in_(select(Booru.id).where(Booru.deleted.is_(False), Booru.listed)))
    shown = {f["name"] for f in found}
    for old, n, t, c in db.execute(aliases.group_by(TagAlias.old_name, Tag.name).order_by(func.sum(Tag.count).desc()).limit(limit)):
        if n not in shown:
            found.append({"name": n, "type": t, "count": c, "alias": old})
            shown.add(n)
    return sorted(found, key=lambda f: -f["count"])[:limit]
