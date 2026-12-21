"""Artist pages: one for each artist, for the whole server.

Tags belong to one booru, so an artist posted in three boorus has three tags. Their page gathers them: any tag of the
artist type, in any booru here, named as the artist or one of their other names, is theirs. Where a booru's tag of that
name is someone else, admins unlink that booru.

Anyone past the new-account hours can edit a page, and every version is kept. Admins can lock one. Someone here can
claim a page as theirs; once admins agree, they can edit and lock it themselves.

An artist can ask that their work not be posted here ("do not post"). Admins set it; uploads and tag changes that add
the artist's tag are then refused in every booru here, proposals from other servers included. An artist who has claimed
their page can lift it.
"""

from __future__ import annotations

import json
import re

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from . import boorus, tags
from .config import settings
from .errors import ServiceError
from .filters import refuse
from .models import (Artist, ArtistClaim, ArtistName, ArtistUnlink, ArtistVersion, Booru, Post, PostTag, Tag, User,
                     utcnow)
from .text import DOMAIN_RE, clean_line, clean_text

MOST_NAMES = 20
MOST_LINKS = 8
MOST_ABOUT = 5000


def clean(name: str) -> str:
    name = name.strip()
    if name.split(":", 1)[0].lower() == "artist":
        name = name.split(":", 1)[1]
    return tags.clean_name(name)


def find(db: Session, name: str) -> Artist | None:
    """The artist going by this name."""
    name = clean(name)
    return db.scalar(select(Artist).join(ArtistName).where(ArtistName.name == name)) if name else None


def unlinked(db: Session, artist: Artist) -> set[int]:
    return set(db.scalars(select(ArtistUnlink.booru_id).where(ArtistUnlink.artist_id == artist.id)))


def of_tag(db: Session, booru: Booru, name: str) -> Artist | None:
    """The artist behind an artist tag in a booru, if their page exists and isn't unlinked there."""
    artist = find(db, name)
    if artist is None or db.get(ArtistUnlink, (artist.id, booru.id)):
        return None
    return artist


def _tags_of(names: list[str], skip: set[int]):
    query = select(Tag.id).where(Tag.type == "artist", Tag.name.in_(names))
    return query.where(Tag.booru_id.not_in(skip)) if skip else query


def boorus_of(db: Session, artist: Artist | None, name: str, ratings: list[str]) -> list[tuple[Booru, str, int]]:
    """Where their work is: each booru, the tag it's under there, and how many posts shown at these ratings."""
    names = [n.name for n in artist.names] if artist else [clean(name)]
    skip = unlinked(db, artist) if artist else set()
    rows = db.execute(select(Booru, Tag.name, func.count(Post.id)).join(Tag, Tag.booru_id == Booru.id)
                      .join(PostTag, PostTag.tag_id == Tag.id).join(Post, Post.id == PostTag.post_id)
                      .where(Tag.id.in_(_tags_of(names, skip)), Post.status == "live", Post.hidden.is_(False),
                             Post.rating.in_(ratings), Booru.deleted.is_(False))
                      .group_by(Booru.id, Tag.name).order_by(func.count(Post.id).desc()))
    return [(b, t, n) for b, t, n in rows]


def work(db: Session, artist: Artist | None, name: str, ratings: list[str], limit: int = 40) -> list[Post]:
    """Their newest posts, in every booru here."""
    names = [n.name for n in artist.names] if artist else [clean(name)]
    skip = unlinked(db, artist) if artist else set()
    return list(db.scalars(select(Post).where(
        exists().where(PostTag.post_id == Post.id, PostTag.tag_id.in_(_tags_of(names, skip))),
        Post.status == "live", Post.hidden.is_(False), Post.rating.in_(ratings))
        .order_by(Post.published_at.desc()).limit(limit)))


def listed(db: Session, start: str = "", query: str = "", limit: int = 200) -> list[Artist]:
    q = select(Artist).order_by(Artist.name)
    if query := clean(query):
        q = q.where(Artist.id.in_(select(ArtistName.artist_id).where(ArtistName.name.contains(query, autoescape=True))))
    elif start:
        q = q.where(Artist.name >= start)
    return list(db.scalars(q.limit(limit)))


def history(db: Session, artist: Artist) -> list[ArtistVersion]:
    return list(db.scalars(select(ArtistVersion).where(ArtistVersion.artist_id == artist.id).order_by(ArtistVersion.id.desc())))


# ---- editing ------------------------------------------------------------------------------------------------------


def is_theirs(artist: Artist | None, user: User | None) -> bool:
    return artist is not None and user is not None and artist.user_id == user.id


def may_edit(db: Session, user: User | None, artist: Artist | None) -> str:
    """Why they can't, or "" if they can."""
    if user is None:
        return "Log in to change this page."
    if user.suspended:
        return "This account is suspended."
    if settings.read_only and not user.is_admin:
        return boorus.read_only_message()
    if user.is_admin or is_theirs(artist, user):
        return ""
    if artist is not None and artist.locked:
        return "This page is locked."
    if boorus.is_new(user):
        return "New accounts can't change artist pages yet."
    return ""


def _account(text: str) -> str:
    text = text.strip().lstrip("@")
    if text.startswith("https://") and "/@" in text:                   # https://server/@name, as Mastodon shows it
        server, _, name = text[8:].partition("/@")
        text = f"{name.strip('/')}@{server}"
    if not text:
        return ""
    name, at, domain = text.partition("@")
    if not (at and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name) and DOMAIN_RE.fullmatch(domain.lower())):
        raise ServiceError("Write their fediverse address as name@server.")
    return f"{name}@{domain.lower()}"


def _links(labels: list[str], values: list[str]) -> list[list[str]]:
    pairs = []
    for label, value in zip(labels, values):
        label, value = clean_line(label, 30), clean_line(value, 300)
        if not label and not value:
            continue
        if not re.fullmatch(r"https?://[^\s\"'<>]+", value):
            raise ServiceError("Each link has to be an address starting with https://.")
        pairs.append([label or value.split("://", 1)[1].split("/", 1)[0], value])
    if len(pairs) > MOST_LINKS:
        raise ServiceError(f"Up to {MOST_LINKS} links.")
    return pairs


def save(db: Session, user: User | None, name: str, other_names: str, about: str, labels: list[str], values: list[str],
         account: str, note: str = "", artist: Artist | None = None) -> Artist:
    """Make or change a page. `artist`: the one being changed; None to start one."""
    if why := may_edit(db, user, artist):
        raise ServiceError(why, 403)
    name = clean(name)
    if not name:
        raise ServiceError("An artist needs a name.")
    others = list(dict.fromkeys(n for n in (clean(w) for w in re.split(r"[\s,]+", other_names or "")) if n and n != name))
    if len(others) > MOST_NAMES:
        raise ServiceError(f"Up to {MOST_NAMES} other names.")
    about = clean_text(about, MOST_ABOUT)
    pairs, account = _links(labels, values), _account(account)
    for taken in [name, *others]:
        owner = find(db, taken)
        if owner is not None and owner is not artist:
            raise ServiceError(f"“{taken}” is already a name of {owner.name}.", 409)
    before = " ".join([artist.about, " ".join(v for _, v in artist.link_list)]) if artist else ""
    text = " ".join([about, " ".join(v for _, v in pairs)])
    boorus.check_links(db, user, None, text, before=before)
    refuse(db, user, None, name, " ".join(others), text, queue=False, before=before)
    links = json.dumps(pairs, ensure_ascii=False)
    if artist is not None and (name, others, about, links, account) == (
            artist.name, artist.other_names, artist.about, artist.links or "[]", artist.account):
        return artist
    if artist is None:
        artist = Artist(name=name)
        db.add(artist)
        boorus.log(db, None, user, f"started the artist page for {name}")
    artist.name, artist.about, artist.links, artist.account, artist.updated_at = name, about, links, account, utcnow()
    wanted = [name, *others]
    for row in list(artist.names):
        if row.name not in wanted:
            artist.names.remove(row)
    db.flush()
    have = {n.name for n in artist.names}
    for n in wanted:
        if n not in have:
            artist.names.append(ArtistName(name=n))
    db.flush()
    db.add(ArtistVersion(artist_id=artist.id, user_id=user.id, name=name, other_names=" ".join(others), about=about,
                         links=links, account=account, note=clean_line(note, 200)))
    db.commit()
    return artist


def revert(db: Session, user: User, artist: Artist, version_id: int) -> Artist:
    old = db.get(ArtistVersion, version_id)
    if old is None or old.artist_id != artist.id:
        raise ServiceError("There's no such version.", 404)
    pairs = json.loads(old.links or "[]")
    return save(db, user, old.name, old.other_names, old.about, [a for a, _ in pairs], [b for _, b in pairs], old.account,
                note=f"back to the version of {old.created_at:%Y-%m-%d %H:%M}", artist=artist)


# ---- what admins and the artist decide ----------------------------------------------------------------------------


def _admin_or_theirs(user: User, artist: Artist) -> None:
    if not (user.is_admin or is_theirs(artist, user)):
        raise ServiceError("Only admins, and the artist once their claim is approved, can do that.", 403)


def set_locked(db: Session, user: User, artist: Artist, locked: bool) -> None:
    _admin_or_theirs(user, artist)
    artist.locked = locked
    boorus.log(db, None, user, f"{'locked' if locked else 'unlocked'} the artist page for {artist.name}")
    db.commit()


def set_dnp(db: Session, user: User, artist: Artist, on: bool, reason: str = "") -> None:
    """Admins set it, at the artist's request. The artist can lift it, not set it: that's for admins to agree to."""
    if on and not user.is_admin:
        raise ServiceError("Only admins can do that. Ask them, from the about page's contact address.", 403)
    _admin_or_theirs(user, artist)
    artist.dnp, artist.dnp_reason = on, clean_line(reason, 300) if on else ""
    boorus.log(db, None, user, f"{'marked' if on else 'unmarked'} {artist.name} as do not post")
    db.commit()


def set_unlinked(db: Session, user: User, artist: Artist, booru: Booru, unlink: bool) -> None:
    if not user.is_admin:
        raise ServiceError("Only admins can do that.", 403)
    row = db.get(ArtistUnlink, (artist.id, booru.id))
    if unlink and row is None:
        db.add(ArtistUnlink(artist_id=artist.id, booru_id=booru.id))
    elif not unlink and row is not None:
        db.delete(row)
    boorus.log(db, booru, user, f"{'unlinked' if unlink else 'linked'} {booru.address}'s {artist.name} tag "
                                f"{'from' if unlink else 'to'} the artist page")
    db.commit()


def claim(db: Session, user: User, artist: Artist, text: str) -> None:
    if artist.user_id is not None:
        raise ServiceError("This page has been claimed already.", 409)
    if db.scalar(select(ArtistClaim.id).where(ArtistClaim.artist_id == artist.id, ArtistClaim.user_id == user.id,
                                              ArtistClaim.status == "open")):
        raise ServiceError("You've asked already. The admins will look at it.", 409)
    if db.scalar(select(func.count()).select_from(ArtistClaim).where(ArtistClaim.user_id == user.id, ArtistClaim.status == "open")) >= 3:
        raise ServiceError("You have three claims waiting already.", 429)
    text = clean_text(text, 1000)
    refuse(db, user, None, text, queue=False)
    db.add(ArtistClaim(artist_id=artist.id, user_id=user.id, text=text))
    db.commit()


def has_claimed(db: Session, user: User | None, artist: Artist | None) -> bool:
    """Whether they have a claim to it waiting."""
    return user is not None and artist is not None and db.scalar(select(ArtistClaim.id).where(
        ArtistClaim.artist_id == artist.id, ArtistClaim.user_id == user.id, ArtistClaim.status == "open")) is not None


def claims(db: Session) -> list[ArtistClaim]:
    return list(db.scalars(select(ArtistClaim).where(ArtistClaim.status == "open").order_by(ArtistClaim.id)))


def decide(db: Session, admin: User, row: ArtistClaim, approve: bool) -> None:
    if not admin.is_admin:
        raise ServiceError("Only admins can do that.", 403)
    if row.status != "open":
        return
    row.status = "approved" if approve else "declined"
    if approve:
        row.artist.user_id = row.user_id
        for other in db.scalars(select(ArtistClaim).where(ArtistClaim.artist_id == row.artist_id, ArtistClaim.status == "open")):
            other.status = "declined"
        boorus.log(db, None, admin, f"agreed that the artist page for {row.artist.name} is {row.user.handle}'s")
    db.commit()


def unclaim(db: Session, user: User, artist: Artist) -> None:
    _admin_or_theirs(user, artist)
    if artist.user_id is not None:
        boorus.log(db, None, user, f"took the artist page for {artist.name} from its claim")
    artist.user_id = None
    db.commit()


def of_user(db: Session, user: User) -> list[Artist]:
    return list(db.scalars(select(Artist).where(Artist.user_id == user.id).order_by(Artist.name)))


# ---- do not post --------------------------------------------------------------------------------------------------


def refuse_dnp(db: Session, booru: Booru, names: dict[str, str | None]) -> None:
    """Raise if these tags would put a do-not-post artist's tag on a post in a booru here."""
    if not booru.local or not names:
        return
    resolved = tags.resolve(db, booru.id, names)
    typed = {n: k for n, k in resolved.items()}
    existing = dict(db.execute(select(Tag.name, Tag.type).where(Tag.booru_id == booru.id, Tag.name.in_(list(typed)))).all())
    artist_names = [n for n, k in typed.items() if (k or existing.get(n)) == "artist"]
    if not artist_names:
        return
    for artist in db.scalars(select(Artist).join(ArtistName).where(ArtistName.name.in_(artist_names), Artist.dnp)):
        if not db.get(ArtistUnlink, (artist.id, booru.id)):
            reason = f" {artist.dnp_reason}" if artist.dnp_reason else ""
            raise ServiceError(f"{artist.name} has asked that their work not be posted here.{reason}", 403)


def by_line(db: Session, post: Post) -> list[tuple[Artist, User]]:
    """The artists of a post who have claimed their page: shown as "by @them"."""
    names = [t.name for t in tags.of(db, post) if t.type == "artist"]
    if not names:
        return []
    found = []
    for artist in db.scalars(select(Artist).join(ArtistName).where(ArtistName.name.in_(names), Artist.user_id.is_not(None))):
        if not db.get(ArtistUnlink, (artist.id, post.booru_id)) and artist.user and not artist.user.deleted:
            found.append((artist, artist.user))
    return found
