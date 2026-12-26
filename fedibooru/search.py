"""Finding posts by their tags and details."""

from __future__ import annotations

import operator
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import exists, func, or_, select
from sqlalchemy.orm import Session, aliased

from .config import RATINGS, settings
from .files import MEDIA_TYPES
from .models import ArtistName, ArtistUnlink, Booru, Favourite, Flag, Follow, PoolPost, Post, PostTag, Tag, TagAlias, User
from .tags import PREFIXES, clean_name

MOST_COUNTED = 10_000             # beyond this many results, we only say "more than"
_COMPARE = {">=": operator.ge, "<=": operator.le, ">": operator.gt, "<": operator.lt, "": operator.eq}
_NUMBERS = {"score": Post.score, "favcount": Post.fav_count, "upvotes": Post.up_votes, "downvotes": Post.down_votes,
            "width": Post.width, "height": Post.height, "id": Post.number}
ORDERS = {"new": Post.sort.desc(), "old": Post.sort.asc(), "score": Post.score.desc(), "favcount": Post.fav_count.desc(), "size": (Post.width * Post.height).desc(),
          "random": func.random()}


@dataclass
class Query:
    wanted: list[str] = field(default_factory=list)
    unwanted: list[str] = field(default_factory=list)
    either: list[str] = field(default_factory=list)
    where: list = field(default_factory=list)
    order: str = "new"
    following: bool = False                         # in:following, only from boorus the person follows
    show_hidden: bool = False                       # status:flagged or status:hidden, for moderators


def ratings_up_to(highest: str) -> list[str]:
    return list(RATINGS[:RATINGS.index(highest) + 1])


def seen_by(user: User | None) -> list[str]:
    """The ratings this person is shown."""
    highest = min(user.show_rating if user else "safe", settings.max_rating, key=RATINGS.index)
    return ratings_up_to(highest)


def numbered(text: str):
    """The condition for posts by number: 8-10, or 8,9,12-14. None if it isn't that."""
    if not re.fullmatch(r"\d{1,12}(-\d{1,12})?(,\d{1,12}(-\d{1,12})?)*", text) or text.count(",") >= 200:
        return None
    alone, ranges = [], []
    for part in text.split(","):
        first, dash, last = part.partition("-")
        if dash:
            ranges.append(Post.number.between(*sorted((int(first), int(last)))))
        else:
            alone.append(int(first))
    return or_(Post.number.in_(alone), *ranges)


def _detail(word: str, value: str):
    """A condition like score:>10, or None if it isn't one."""
    if word == "id" and (condition := numbered(value)) is not None:
        return condition
    if word == "rating":
        full = next((r for r in RATINGS if value and r.startswith(value)), None)
        return Post.rating == full if full else None
    if word in _NUMBERS:
        m = re.fullmatch(r"(>=|<=|>|<|)(-?\d{1,12})", value)
        return _COMPARE[m[1]](_NUMBERS[word], int(m[2])) if m else None
    if word == "date":
        m = re.fullmatch(r"(>=|<=|>|<|)(\d{4}-\d\d-\d\d)", value)
        try:
            day = datetime.fromisoformat(m[2]) if m else None
        except ValueError:
            day = None
        if day is None:
            return None
        after = day + timedelta(days=1)
        return {"": (Post.published_at >= day) & (Post.published_at < after), ">": Post.published_at >= after,
                ">=": Post.published_at >= day, "<": Post.published_at < day, "<=": Post.published_at < after}[m[1]]
    if word in ("user", "fav") and value:
        name, _, domain = value.lstrip("@").partition("@")
        who = select(User.id).where(func.lower(User.username) == name, User.domain == (domain or settings.domain),
                                    User.deleted.is_(False))
        return Post.uploader_id.in_(who) if word == "user" else Post.id.in_(
            select(Favourite.post_id).where(Favourite.user_id.in_(who)))
    if word == "file" and value:                         # file:png, file:video, file:png,gif
        kinds = {"picture": "image/", "image": "image/", "video": "video/", "sound": "audio/", "audio": "audio/"}
        found = []
        for one in value.split(","):
            one = {"jpeg": "jpg"}.get(one.strip(".").lower(), one.strip(".").lower())
            if one in kinds:
                found.append(Post.media_type.startswith(kinds[one]))
            elif one in MEDIA_TYPES:
                found.append(Post.ext == one)
            else:
                return None
        return or_(*found)
    if word == "pool" and value:                         # pool:12, pool:any, pool:none
        in_pool = select(PoolPost.post_id)
        if value in ("any", "none"):
            return Post.id.in_(in_pool) if value == "any" else Post.id.not_in(in_pool)
        return Post.id.in_(in_pool.where(PoolPost.pool_id == int(value))) if value.isdigit() and len(value) < 12 else None
    if word == "parent" and value:                       # parent:12 finds post 12 and its children; parent:any, parent:none
        if value in ("any", "none"):
            return Post.parent_id.is_not(None) if value == "any" else Post.parent_id.is_(None)
        if not value.isdigit() or len(value) > 12:
            return None
        parent = aliased(Post)
        that = select(parent.id).where(parent.booru_id == Post.booru_id, parent.number == int(value)).scalar_subquery()
        return (Post.parent_id == that) | (Post.id == that)
    if word == "child" and value in ("any", "none"):     # whether a post has children
        child = aliased(Post)
        has = exists().where(child.parent_id == Post.id, child.status == "live")
        return has if value == "any" else ~has
    if word == "in" and value == "here":                 # from this server's boorus, not those of others
        return Post.booru_id.in_(select(Booru.id).where(Booru.local))
    if word == "status" and value == "flagged":
        return Post.id.in_(select(Flag.post_id).where(Flag.open))
    if word == "status" and value == "hidden":
        return Post.hidden
    if word in ("md5", "sha256") and re.fullmatch(r"[0-9a-f]{32}|[0-9a-f]{64}", value):
        return (Post.md5 if word == "md5" else Post.sha256) == value
    if word == "source" and value:
        return Post.source == "" if value == "none" else Post.source.contains(value, autoescape=True)
    return None


def parse(text: str) -> Query:
    q = Query()
    for word in (text or "").lower().split()[:40]:
        sign = word[0] if word[0] in "-~" and len(word) > 1 else ""
        word = word[len(sign):]
        prefix, colon, value = word.partition(":")
        if colon and prefix == "order" and value in ORDERS:
            q.order = value
            continue
        if word == "in:following" and not sign:
            q.following = True
            continue
        if colon and (condition := _detail(prefix, value)) is not None:
            q.where.append(~condition if sign == "-" else condition)
            q.show_hidden = q.show_hidden or (prefix == "status" and value in ("flagged", "hidden") and not sign)
            continue
        if colon and value and prefix in PREFIXES:          # artist:name finds the tag, whatever its type
            word = value
        name = "*".join(clean_name(part) if part.strip("_") else part for part in word.split("*")) if "*" in word else clean_name(word)
        if name.strip("*"):
            {"-": q.unwanted, "~": q.either, "": q.wanted}[sign].append(name)
    if len(q.either) == 1:
        q.wanted.append(q.either.pop())
    return q


def _tags(names: list[str], booru: Booru | None):
    """The ids of the tags with any of these names."""
    plain = [n for n in names if "*" not in n]
    # An alias finds the tag it stands for, in each booru that has it.
    match = (Tag.name.in_(plain) | exists().where(TagAlias.booru_id == Tag.booru_id, TagAlias.new_name == Tag.name,
                                                  TagAlias.old_name.in_(plain))) if plain else None
    if plain:
        # Any name of an artist finds their tags under their other names, in boorus not unlinked from their page.
        same = select(ArtistName.artist_id).where(ArtistName.name.in_(plain))
        match = match | ((Tag.type == "artist") & exists().where(
            ArtistName.name == Tag.name, ArtistName.artist_id.in_(same),
            ~exists().where(ArtistUnlink.artist_id == ArtistName.artist_id, ArtistUnlink.booru_id == Tag.booru_id)))
    for name in names:
        if "*" in name:
            like = name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_").replace("*", "%")
            match = Tag.name.like(like, escape="\\") if match is None else match | Tag.name.like(like, escape="\\")
    query = select(Tag.id).where(match)
    return query.where(Tag.booru_id == booru.id) if booru is not None else query


def _has(ids, many: bool):
    """The condition that a post has any of these tags."""
    pt = PostTag.__table__.alias()
    # For many tags, the + 0 makes SQLite go through the post's few tags instead of looking up each of the many.
    return exists().where(pt.c.post_id == Post.id, (pt.c.tag_id + 0 if many else pt.c.tag_id).in_(ids))


def build(db: Session, q: Query, booru: Booru | None, user: User | None, ratings: list[str] | None = None):
    """The ids of the posts found, in order. None if a tag that's needed doesn't exist."""
    query = select(Post.id).where(Post.status == "live", Post.rating.in_(ratings or seen_by(user)))
    order = ORDERS[q.order]
    from .boorus import moderates
    if not (q.show_hidden and booru is not None and moderates(db, user, booru)):
        query = query.where(Post.hidden.is_(False))         # hidden by flags: only its moderators look for them
    follows = select(Follow.booru_id).where(Follow.user_id == (user.id if user else -1))
    if booru is not None:
        query = query.where(Post.booru_id == booru.id)
        if q.following:
            query = query.where(Post.booru_id.in_(follows))
    elif q.following:                                       # those they chose, also ones that aren't listed
        query = query.where(Post.booru_id.in_(follows.join(Booru, Booru.id == Follow.booru_id).where(Booru.deleted.is_(False))))
    else:
        query = query.where(Post.booru_id.in_(select(Booru.id).where(Booru.deleted.is_(False), Booru.listed)))

    # Start from the rarest tag: there are fewest posts to look at.
    groups = []
    for name in dict.fromkeys(q.wanted):
        rows = db.execute(select(Tag.id, Tag.count).where(Tag.id.in_(_tags([name], booru)))).all()
        if not rows:
            return None
        groups.append((sum(n for _, n in rows), "*" in name, [i for i, _ in rows], name))
    groups.sort(key=lambda g: g[:2])
    for i, (count, wild, ids, name) in enumerate(groups):
        if i == 0 and not wild and len(ids) <= 500:
            query = query.join(PostTag, PostTag.post_id == Post.id).where(PostTag.tag_id.in_(ids))
            if q.order in ("new", "old"):
                order = PostTag.sort.desc() if q.order == "new" else PostTag.sort.asc()
        elif i == 0 and count <= MOST_COUNTED * 2:           # a wildcard for rare tags: gather their posts first
            query = query.where(Post.id.in_(select(PostTag.post_id).where(PostTag.tag_id.in_(_tags([name], booru)))))
        else:
            query = query.where(_has(ids if len(ids) <= 500 else _tags([name], booru), wild))
    if q.either:
        query = query.where(_has(_tags(q.either, booru), any("*" in n for n in q.either)))
    hidden = [n for n in (user.hidden_tags.split() if user else []) if n not in q.wanted and n not in q.either]
    if unwanted := [*q.unwanted, *hidden]:
        query = query.where(~_has(_tags(unwanted, booru), any("*" in n for n in unwanted)))
    for condition in q.where:
        query = query.where(condition)
    return query.order_by(order, Post.id.desc())


def find(db: Session, text: str, booru: Booru | None, user: User | None, page: int = 1,
         size: int | None = None) -> tuple[list[Post], int]:
    """A page of results, and how many there are in all (no more than MOST_COUNTED + 1). `size`: as many as the booru,
    or the server, shows on a page."""
    size = size or (booru.page_size if booru is not None else settings.posts_per_page)
    query = build(db, parse(text), booru, user)
    if query is None:
        return [], 0
    ids = list(db.scalars(query.limit(size).offset(size * (max(page, 1) - 1))))
    total = db.scalar(select(func.count()).select_from(query.order_by(None).limit(MOST_COUNTED + 1).subquery())) or 0
    posts = {p.id: p for p in db.scalars(select(Post).where(Post.id.in_(ids)))}
    return [posts[i] for i in ids if i in posts], total


def by_number(db: Session, text: str, booru: Booru, user: User | None, page: int = 1) -> tuple[list[Post], int] | None:
    """Chosen posts, such as those just uploaded, the newest first. Unlike a search, it shows people their own whatever
    the rating, and while they wait for approval, which moderators see too. None if `text` isn't numbers."""
    from .boorus import moderates
    chosen = numbered(text)
    if chosen is None:
        return None
    moderator, mine = moderates(db, user, booru), Post.uploader_id == (user.id if user else -1)
    query = select(Post).where(Post.booru_id == booru.id, chosen, Post.rating.in_(seen_by(user)) | mine)
    query = query.where(Post.status.in_(("live", "held"))) if moderator else query.where(
        Post.hidden.is_(False), (Post.status == "live") | ((Post.status == "held") & mine))
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    size = booru.page_size
    return list(db.scalars(query.order_by(Post.sort.desc(), Post.id.desc()).limit(size).offset(size * (page - 1)))), total


def beside(db: Session, post: Post, text: str, user: User | None) -> tuple[Post | None, Post | None]:
    """The posts before and after this one among the results, newest first."""
    q = parse(text)
    q.order = "new"
    query = build(db, q, post.booru, user)
    if query is None:
        return None, None
    newer = db.scalar(query.order_by(None).where(Post.sort > post.sort).order_by(Post.sort.asc()).limit(1))
    older = db.scalar(query.order_by(None).where(Post.sort < post.sort).order_by(Post.sort.desc()).limit(1))
    return (db.get(Post, newer) if newer else None), (db.get(Post, older) if older else None)


def tags_among(db: Session, posts: list[Post], limit: int = 30) -> list[Tag]:
    """The tags most common on these posts, for the side of the page."""
    if not posts:
        return []
    ids = db.execute(select(PostTag.tag_id, func.count().label("n")).where(PostTag.post_id.in_([p.id for p in posts]))
                     .group_by(PostTag.tag_id).order_by(func.count().desc()).limit(limit)).all()
    return merge(list(db.scalars(select(Tag).where(Tag.id.in_([i for i, _ in ids])))))


def merge(found: list[Tag]) -> list[Tag]:
    """One entry for each name: the same tag may be in several boorus."""
    from .tags import TYPES
    by_name: dict[str, Tag] = {}
    for tag in found:
        if tag.name not in by_name or tag.count > by_name[tag.name].count:
            by_name[tag.name] = tag
    return sorted(by_name.values(), key=lambda t: (TYPES.index(t.type), -t.count, t.name))   # the most used first
