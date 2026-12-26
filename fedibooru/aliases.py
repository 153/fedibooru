"""Aliases and implications: how a booru's tags are written, and what they bring along. Its moderators decide.

An alias, kitty → cat: whoever types kitty gets cat, and a search for kitty finds cat. Posts that had kitty get cat.
An implication, kitten → cat: a post with kitten gets cat too, now and whenever it's tagged.
"""

from __future__ import annotations

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from . import boorus, tags
from .errors import ServiceError
from .models import Booru, Post, PostTag, Tag, TagAlias, TagChange, TagImplication, User

MOST = 10_000                  # of each, per booru


def _name(text: str) -> str:
    names = tags.parse(text)                              # refuses forbidden tags and search words
    if len(names) != 1:
        raise ServiceError("Give one tag on each side.")
    return next(iter(names))


def check_names(old: str, new: str) -> tuple[str, str]:
    old, new = _name(old), _name(new)
    if old == new:
        raise ServiceError("A tag can't be an alias for itself.")
    return old, new


def lists(db: Session, booru: Booru) -> tuple[list[TagAlias], list[TagImplication]]:
    return (list(db.scalars(select(TagAlias).where(TagAlias.booru_id == booru.id).order_by(TagAlias.old_name))),
            list(db.scalars(select(TagImplication).where(TagImplication.booru_id == booru.id)
                            .order_by(TagImplication.name, TagImplication.implies))))


def _too_many(db: Session, model, booru: Booru) -> None:
    if (db.scalar(select(func.count()).select_from(model).where(model.booru_id == booru.id)) or 0) >= MOST:
        raise ServiceError(f"A booru can have up to {MOST:,} of these.")


def _posts_with(db: Session, booru: Booru, name: str) -> list[Post]:
    has = select(PostTag.post_id).join(Tag, PostTag.tag_id == Tag.id).where(Tag.booru_id == booru.id, Tag.name == name)
    return list(db.scalars(select(Post).where(Post.id.in_(has), Post.status != "removed").order_by(Post.id)))


def _note(db: Session, user: User | None, post: Post, added: list[str], removed: list[str], why: str) -> None:
    from .ap import outbound
    if added or removed:
        db.add(TagChange(post_id=post.id, user_id=user.id if user else None, added=" ".join(added),
                         removed=" ".join(removed), note=why))
        if post.status == "live":
            outbound.announce_post(db, post)


def check_alias(db: Session, booru: Booru, old: str, new: str) -> tuple[str, str]:
    """The names as they're kept, if this alias can be made."""
    old, new = check_names(old, new)
    if was := db.scalar(select(TagAlias).where(TagAlias.booru_id == booru.id, TagAlias.old_name == old)):
        raise ServiceError(f"“{old}” is already an alias for “{was.new_name}”.")
    if further := tags.aliased(db, booru.id, [new]).get(new):
        raise ServiceError(f"“{new}” is itself an alias for “{further}”. Use “{further}”.")
    return old, new


def check_implication(db: Session, booru: Booru, name: str, implies: str) -> tuple[str, str]:
    name, implies = _name(name), _name(implies)
    follow = tags.aliased(db, booru.id, [name, implies])
    name, implies = follow.get(name, name), follow.get(implies, implies)
    if name == implies:
        raise ServiceError("A tag can't imply itself.")
    if db.scalar(select(TagImplication.id).where(TagImplication.booru_id == booru.id, TagImplication.name == name,
                                                 TagImplication.implies == implies)):
        raise ServiceError(f"“{name}” already implies “{implies}”.")
    if name in tags.implied(db, booru.id, [implies]):
        raise ServiceError(f"“{implies}” already implies “{name}”, so this would go round in a circle.")
    return name, implies


def add_alias(db: Session, user: User | None, booru: Booru, old: str, new: str, moderated: bool = True) -> int:
    """Make `old` an alias for `new`. Returns how many posts were changed. `moderated`: False for the import, which
    the server's admin runs."""
    from .ap import outbound
    if moderated:
        boorus.must_moderate(db, user, booru)
    old, new = check_alias(db, booru, old, new)
    _too_many(db, TagAlias, booru)
    # Aliases that led to the old name lead to the new one, and implications move over.
    db.execute(update(TagAlias).where(TagAlias.booru_id == booru.id, TagAlias.new_name == old).values(new_name=new))
    for rule in db.scalars(select(TagImplication).where(TagImplication.booru_id == booru.id,
                                                        (TagImplication.name == old) | (TagImplication.implies == old))):
        name, implies = (new if rule.name == old else rule.name), (new if rule.implies == old else rule.implies)
        same = db.scalar(select(TagImplication.id).where(TagImplication.booru_id == booru.id, TagImplication.name == name,
                                                          TagImplication.implies == implies))
        if name == implies or same:
            db.delete(rule)
        else:
            rule.name, rule.implies = name, implies
    db.add(TagAlias(booru_id=booru.id, old_name=old, new_name=new, user_id=user.id if user else None))
    db.flush()
    kind = db.scalar(select(Tag.type).where(Tag.booru_id == booru.id, Tag.name == old))
    moved = 0
    for post in _posts_with(db, booru, old):
        removed = tags.take(db, post, [old], follow=False)
        added = tags.put(db, post, {old: None}, retype=False)  # becomes the new name, and what it implies
        _note(db, user, post, added, removed, f"alias: {old} → {new}")
        moved += 1
    target = db.scalar(select(Tag).where(Tag.booru_id == booru.id, Tag.name == new))
    if target is not None and kind and kind != "general" and target.type == "general":
        target.type = kind                                  # artist:kitty → cat makes cat an artist
    boorus.log(db, booru, user, f"made “{old}” an alias for “{new}”" + (f", changing {moved} post{'' if moved == 1 else 's'}" if moved else ""))
    db.commit()
    outbound.wake()
    return moved


def add_implication(db: Session, user: User | None, booru: Booru, name: str, implies: str, moderated: bool = True) -> int:
    """Posts with `name` get `implies` too. Returns how many posts were changed."""
    from .ap import outbound
    if moderated:
        boorus.must_moderate(db, user, booru)
    name, implies = check_implication(db, booru, name, implies)
    _too_many(db, TagImplication, booru)
    db.add(TagImplication(booru_id=booru.id, name=name, implies=implies, user_id=user.id if user else None))
    db.flush()
    changed = 0
    for post in _posts_with(db, booru, name):
        added = tags.put(db, post, {}, retype=False)
        _note(db, user, post, added, [], f"implication: {name} → {implies}")
        changed += bool(added)
    boorus.log(db, booru, user, f"made “{name}” imply “{implies}”" + (f", changing {changed} post{'' if changed == 1 else 's'}" if changed else ""))
    db.commit()
    outbound.wake()
    return changed


def remove(db: Session, user: User, booru: Booru, kind: str, rule_id: int) -> None:
    """Posts keep the tags they have."""
    boorus.must_moderate(db, user, booru)
    model = TagAlias if kind == "alias" else TagImplication
    rule = db.get(model, rule_id)
    if rule is None or rule.booru_id != booru.id:
        raise ServiceError("That's gone already.", 404)
    said = (f"took away the alias “{rule.old_name}” → “{rule.new_name}”" if kind == "alias"
            else f"took away the implication “{rule.name}” → “{rule.implies}”")
    db.delete(rule)
    boorus.log(db, booru, user, said)
    db.commit()
