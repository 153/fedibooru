"""Posts: adding them, changing their tags and details, approving, removing, favourites.

What's done to a booru here happens at once. What's done to one elsewhere becomes a proposal, which its server answers.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from . import artists, boorus, files, filters, ratelimit, tags, urls
from .config import RATINGS, settings
from .errors import ServiceError
from .models import BannedFile, Booru, Comment, CommentVote, Favourite, Flag, Post, PostTag, Proposal, Report, TagChange, User, Vote, utcnow
from .text import clean_text, clean_url

MAX_DESCRIPTION = 5000


def sort_key(when: datetime) -> int:
    return int(when.replace(tzinfo=timezone.utc).timestamp() * 1_000_000)


def get(db: Session, booru: Booru, number: int) -> Post | None:
    return db.scalar(select(Post).where(Post.booru_id == booru.id, Post.number == number))


def can_see(db: Session, user: User | None, post: Post) -> bool:
    """Whether they may open it at all. Whether its rating is above what they chose is another question."""
    if post.status == "live":
        return True
    return post.status == "held" and user is not None and (post.uploader_id == user.id or boorus.moderates(db, user, post.booru))


# ---- adding ---------------------------------------------------------------------------------------------


def _check_rating(booru: Booru, rating: str) -> None:
    if rating not in RATINGS:
        raise ServiceError("Choose a rating.")
    if RATINGS.index(rating) > RATINGS.index(booru.max_rating):
        raise ServiceError(f"This booru only takes posts rated up to “{booru.max_rating}”.", 403)


def _check_file(db: Session, booru: Booru, user: User, picture: files.Picture) -> None:
    if is_banned(db, picture.sha256, booru):
        raise ServiceError("This picture was removed before and can't be posted again.", 403)
    same = db.scalar(select(Post).where(Post.booru_id == booru.id, Post.sha256 == picture.sha256,
                                        Post.status.in_(("live", "held"))))
    if same is not None:
        raise ServiceError(f"This picture is already here, as post {same.number}." if same.status == "live"
                           else "This picture is already waiting for approval.", 409)
    size = len(picture.data)
    if settings.booru_storage_mb and used(db, Post.booru_id == booru.id) + size > settings.booru_storage_mb * 1_000_000:
        raise ServiceError("This booru has used all its space.", 413)
    if settings.person_storage_mb and not user.is_admin and \
            used(db, Post.uploader_id == user.id) + size > settings.person_storage_mb * 1_000_000:
        raise ServiceError("You've used all the space a person has on this server.", 413)


def used(db: Session, *where) -> int:
    here = select(Booru.id).where(Booru.local)
    return db.scalar(select(func.sum(Post.size)).where(Post.status != "removed", Post.booru_id.in_(here), *where)) or 0


def is_banned(db: Session, sha256: str, booru: Booru | None = None) -> bool:
    where = BannedFile.booru_id.is_(None)
    if booru is not None:
        where = or_(where, BannedFile.booru_id == booru.id)
    return db.scalar(select(BannedFile.id).where(BannedFile.sha256 == sha256, where).limit(1)) is not None


def upload(db: Session, user: User, booru: Booru, data: bytes, tag_text: str, rating: str, source: str = "",
           description: str = "") -> Post | Proposal:
    """From someone here."""
    from .ap import outbound
    boorus.may_upload(db, user, booru)
    _check_rating(booru, rating)
    names = tags.parse(tag_text) or {tags.UNTAGGED: None}
    boorus.check_links(db, user, booru, description)
    filters.refuse(db, user, booru, tag_text, source, description)
    new = boorus.is_new(user) and not boorus.moderates(db, user, booru)
    if wait := ratelimit.uploads.wait((user.id,)) or (new and ratelimit.new_uploads.wait((user.id,))):
        raise ServiceError(f"That's many uploads in a short time. Try again in {ratelimit.minutes(wait)}.", 429, wait)
    if new:
        ratelimit.new_uploads.count((user.id,))
    picture = files.read(data)
    source, description = clean_url(source), clean_text(description, MAX_DESCRIPTION)
    if booru.local:
        post = add(db, user, booru, picture, names, rating, source, description)
        db.commit()
        ratelimit.uploads.count((user.id,))
        outbound.wake()
        return post
    if is_banned(db, picture.sha256):
        raise ServiceError("This picture was removed before and can't be posted again.", 403)
    if booru.max_file_bytes and len(picture.data) > booru.max_file_bytes:
        raise ServiceError(f"{booru.domain} takes pictures of up to {booru.max_file_bytes / 1_000_000:g} MB.", 413)
    if db.scalar(select(Post.id).where(Post.booru_id == booru.id, Post.sha256 == picture.sha256, Post.status == "live")):
        raise ServiceError("This picture is already in that booru.", 409)
    files.save(picture)
    ap_id = urls.new_proposal()
    row = _propose(db, user, booru, "upload", ap_id, {
        "type": "BooruUpload", "url": f"{ap_id}/file", "mediaType": picture.media_type, "sha256": picture.sha256,
        "rating": rating, "booruTags": tag_list(names), "sourceUrl": source, "description": description},
        file=f"{picture.sha256}.{picture.ext}")
    ratelimit.uploads.count((user.id,))
    return row


def add(db: Session, user: User, booru: Booru, picture: files.Picture, names: dict[str, str | None], rating: str,
        source: str, description: str) -> Post:
    """Put a picture in a booru here: live, or waiting for a moderator. The caller commits."""
    boorus.may_upload(db, user, booru)
    _check_rating(booru, rating)
    tags.check(names)
    artists.refuse_dnp(db, booru, names)
    filters.refuse(db, user, booru, " ".join(names), source, description)
    check_quality(db, user, booru, picture.width, picture.height, names, source)
    boorus.check_room(db, user, booru)
    _check_file(db, booru, user, picture)
    files.save(picture)
    number = db.scalar(update(Booru).where(Booru.id == booru.id).values(last_number=Booru.last_number + 1)
                       .returning(Booru.last_number).execution_options(synchronize_session=False))
    _check_file(db, booru, user, picture)          # now that nobody else can write, in case it was sent twice at once
    now = utcnow()
    post = Post(booru_id=booru.id, number=number, ap_id=urls.post(booru.name, number), uploader_id=user.id, status="held",
                sha256=picture.sha256, md5=hashlib.md5(picture.data).hexdigest(), ext=picture.ext, media_type=picture.media_type, size=len(picture.data),
                width=picture.width, height=picture.height, rating=rating, source=source, description=description,
                sort=sort_key(now), published_at=now, updated_at=now, score=0)
    post.booru, post.uploader = booru, user
    db.add(post)
    db.flush()
    added = tags.put(db, post, names, retype=boorus.moderates(db, user, booru))
    db.add(TagChange(post_id=post.id, user_id=user.id, added=" ".join(added), note=f"uploaded, rated {rating}"))
    if boorus.known(db, user, booru) and not filters.holds(db, user, booru, " ".join(names), source, description):
        _go_live(db, post)
    db.flush()
    from . import alike
    post.look_alikes = alike.note(db, post)          # not kept: for the uploader's answer, now
    return post


def check_quality(db: Session, user: User, booru: Booru, width: int | None, height: int | None, names, source: str) -> None:
    """The booru's rules for uploads. Not for its moderators."""
    if boorus.moderates(db, user, booru):
        return
    if width and booru.min_width and width < booru.min_width:
        raise ServiceError(f"This booru takes pictures at least {booru.min_width:,} pixels wide. This one is {width:,}.", 422)
    if height and booru.min_height and height < booru.min_height:
        raise ServiceError(f"This booru takes pictures at least {booru.min_height:,} pixels tall. This one is {height:,}.", 422)
    real = [n for n in names if n not in (tags.UNTAGGED, "tagme")]
    if booru.min_tags and len(real) < booru.min_tags:
        raise ServiceError(f"This booru needs at least {booru.min_tags} tag{'s' if booru.min_tags != 1 else ''} on each upload. "
                           f"This one has {len(real)}.", 422)
    if booru.need_source and not source:
        raise ServiceError("This booru needs a source for each upload: where the picture is from.", 422)


def _go_live(db: Session, post: Post) -> None:
    from .ap import outbound
    now = utcnow()
    post.status, post.published_at, post.updated_at, post.sort = "live", now, now, sort_key(now)
    db.flush()
    db.execute(update(PostTag).where(PostTag.post_id == post.id).values(sort=post.sort))
    tags.count(db, post, 1)
    post.booru.post_count = Booru.post_count + 1
    db.flush()
    outbound.announce_post(db, post, created=True)


def approve(db: Session, user: User, post: Post) -> None:
    from .ap import outbound
    boorus.must_moderate(db, user, post.booru)
    if post.status != "held":
        raise ServiceError("This post isn't waiting any more.")
    _go_live(db, post)
    proposal = db.scalar(select(Proposal).where(Proposal.post_id == post.id, Proposal.kind == "upload", Proposal.status == "held"))
    if proposal is not None:
        proposal.status = "accepted"
        outbound.answer(db, proposal)
    boorus.log(db, post.booru, user, f"approved post {post.number}")
    db.commit()
    outbound.wake()


# ---- changing tags and details ----------------------------------------------------------------------------


def tag_list(names: dict[str, str | None]) -> list[dict]:
    """As they're sent to other servers."""
    return [{"name": n, "tagType": t} if t else {"name": n} for n, t in names.items()]


def _propose(db: Session, user: User, booru: Booru, kind: str, ap_id: str, body: dict, **values) -> Proposal:
    from .ap import outbound
    row = Proposal(ap_id=ap_id, kind=kind, author_id=user.id, booru_id=booru.id, status="sending", body=json.dumps(body),
                   tries=0, **values)
    row.author, row.booru = user, booru
    db.add(row)
    db.flush()
    outbound.send_proposal(db, row)
    db.commit()
    outbound.wake()
    return row


def edit(db: Session, user: User, post: Post, tag_text: str, before: str, rating: str, source: str,
         description: str) -> Proposal | None:
    """`before`: the tags the person was shown. Only what they changed is sent, so two people can tag a post at once."""
    from .ap import outbound
    boorus.may_upload(db, user, post.booru)
    wanted, old = tags.parse(tag_text), tags.parse(before)
    put = {n: t or "general" if n in old else t for n, t in wanted.items()
           if n not in old or (t or "general") != (old[n] or "general")}
    take = [n for n in old if n not in wanted]
    source, description = clean_url(source), clean_text(description, MAX_DESCRIPTION)
    if description != post.description:
        boorus.check_links(db, user, post.booru, description, before=post.description)
    details = {k: v for k, v in {"rating": rating, "source": source, "description": description}.items() if v != getattr(post, k)}
    if not (put or take or details):
        return None
    if wait := ratelimit.tag_changes.wait((user.id,)):
        raise ServiceError(f"That's many changes in a short time. Try again in {ratelimit.minutes(wait)}.", 429, wait)
    ratelimit.tag_changes.count((user.id,))
    if post.booru.local:
        apply(db, user, post, put, take, **details)
        db.commit()
        outbound.wake()
        return None
    body = {"type": "BooruTagChange", "post": post.ap_id, "addTags": tag_list(put), "removeTags": take}
    body |= {{"source": "sourceUrl"}.get(k, k): v for k, v in details.items()}
    return _propose(db, user, post.booru, "tags", urls.new_proposal(), body, post_id=post.id)


def may_describe(db: Session, user: User, post: Post) -> bool:
    """The rating and description matter more than a tag, so not everyone can change them."""
    return post.uploader_id == user.id or boorus.known(db, user, post.booru)


def apply(db: Session, user: User, post: Post, put: dict[str, str | None], take: list[str], rating: str | None = None,
          source: str | None = None, description: str | None = None, dnp: bool = True) -> bool:
    """`dnp`: False when undoing someone's changes, which may put back a tag that's now do-not-post."""
    """Change a post in a booru here, and say whether anything changed. The caller commits."""
    from .ap import outbound
    moderator = boorus.moderates(db, user, post.booru)
    boorus.may_upload(db, user, post.booru)
    if post.status == "removed":
        raise ServiceError("This post has been removed.", 410)
    if post.tags_locked and not moderator:
        raise ServiceError("A moderator has locked this post's tags.", 403)
    tags.check(put)
    if dnp:
        artists.refuse_dnp(db, post.booru, put)
    filters.refuse(db, user, post.booru, " ".join(put), source or "", description or "", queue=False,
                   before=" ".join([post.source, post.description]))
    notes = []
    if rating is not None and rating != post.rating:
        _check_rating(post.booru, rating)
        if not may_describe(db, user, post):
            raise ServiceError("Only the uploader and people known in this booru can change the rating.", 403)
        notes.append(f"rating: {post.rating} → {rating}")
        post.rating = rating
    if description is not None and description != post.description:
        if not may_describe(db, user, post):
            raise ServiceError("Only the uploader and people known in this booru can change the description.", 403)
        post.description = description
        notes.append("changed the description")
    if source is not None and source != post.source:
        notes.append(f"source: {source or 'none'}")
        post.source = source
    types = {t.name: t.type for t in tags.of(db, post)}
    removed = tags.take(db, post, take)
    added = tags.put(db, post, put, retype=moderator)
    if back := set(added) & set(removed):                          # taken off, but put back: something here implies it
        added, removed = [t for t in added if t not in back], [t for t in removed if t not in back]
    left = tags.names_of(db, post)
    if not left:
        added += tags.put(db, post, {tags.UNTAGGED: None}, retype=False)
    elif tags.UNTAGGED in left and tags.UNTAGGED not in put and added:
        removed += tags.take(db, post, [tags.UNTAGGED])              # someone has tagged it
    now = tags.of(db, post)
    tags.check([t.name for t in now])
    notes += [f"{t.name} is now {t.type}" for t in now if types.get(t.name, t.type) != t.type]
    if not (added or removed or notes):
        return False
    post.updated_at = utcnow()
    db.add(TagChange(post_id=post.id, user_id=user.id, added=" ".join(added), removed=" ".join(removed), note="; ".join(notes)))
    db.flush()
    if post.status == "live":
        outbound.announce_post(db, post)
    return True


MOST_IN_BULK = 1000


def may_bulk(db: Session, user: User | None, booru: Booru) -> bool:
    """Changing many posts at once: for people whose uploads needn't wait, in boorus here."""
    if user is None or not booru.local:
        return False
    try:
        boorus.may_upload(db, user, booru)
    except ServiceError:
        return False
    return boorus.known(db, user, booru)


def bulk_change(text: str) -> tuple[dict[str, str | None], list[str]]:
    """Tags to add, and those with - before them to take away."""
    words = [w for w in re.split(r"[\s,]+", text or "") if w]
    put = tags.parse(" ".join(w for w in words if not w.startswith("-")))
    take = []
    for word in (w[1:] for w in words if w.startswith("-")):
        prefix, colon, rest = word.partition(":")
        if name := tags.clean_name(rest if colon and rest and prefix.lower() in tags.PREFIXES else word):
            take.append(name)
    if not (put or take):
        raise ServiceError("Type the tags to add, and the ones to take away with - before them.")
    if both := set(put) & set(take):
        raise ServiceError(f"“{sorted(both)[0]}” is both added and taken away.")
    return put, take


def bulk(db: Session, user: User, booru: Booru, text: str, numbers: list[int], search_text: str | None = None
         ) -> tuple[int, int, list[str]]:
    """Change the tags of the posts with these numbers, or, for a moderator, of every post a search finds.
    Returns how many changed, how many already were that way, and what went wrong with others."""
    from . import search
    from .ap import outbound
    if not may_bulk(db, user, booru):
        raise ServiceError("Changing many posts at once is for people whose posts here don't wait for a moderator.", 403)
    moderator = boorus.moderates(db, user, booru)
    put, take = bulk_change(text)
    if search_text is not None:
        if not moderator:
            raise ServiceError("Only this booru's moderators can change every post in a search.", 403)
        found, total = search.find(db, search_text, booru, user, 1, MOST_IN_BULK)
        if total > MOST_IN_BULK:
            raise ServiceError(f"That search finds more than {MOST_IN_BULK:,} posts. Narrow it down, and do it in parts.")
    else:
        numbers = sorted(set(numbers))
        if not numbers:
            raise ServiceError("Tick the posts to change first.")
        if len(numbers) > MOST_IN_BULK:
            raise ServiceError(f"That's more than {MOST_IN_BULK:,} posts.")
        found = list(db.scalars(select(Post).where(Post.booru_id == booru.id, Post.number.in_(numbers),
                                                    Post.status != "removed").order_by(Post.number)))
    if not moderator:
        if ratelimit.tag_changes.wait((user.id,)) or len(found) > ratelimit.tag_changes.limit:
            raise ServiceError(f"You can change up to {ratelimit.tag_changes.limit} posts in ten minutes. Try fewer, or later.", 429)
    changed, same, problems = 0, 0, []
    for post in found:
        number = post.number
        try:
            if apply(db, user, post, dict(put), list(take)):
                db.commit()                                    # each on its own, so one that can't doesn't undo the rest
                changed += 1
                if not moderator:
                    ratelimit.tag_changes.count((user.id,))
            else:
                same += 1
        except ServiceError as e:
            db.rollback()
            problems.append(f"Post {number}: {e.message}")
    outbound.wake()
    return changed, same, problems


def undo(db: Session, user: User, change: TagChange) -> None:
    """Put back the tags as they were before one change, leaving later ones alone."""
    from .ap import outbound
    apply(db, user, change.post, {n: None for n in change.removed.split()}, change.added.split())
    db.commit()
    outbound.wake()


def lock(db: Session, user: User, post: Post, locked: bool) -> None:
    boorus.must_moderate(db, user, post.booru)
    post.tags_locked = locked
    boorus.log(db, post.booru, user, f"{'locked' if locked else 'unlocked'} the tags of post {post.number}")
    db.commit()


# ---- removing -----------------------------------------------------------------------------------------------


def drop(db: Session, post: Post, reason: str) -> None:
    """Stop showing a post and forget what's in it. The caller commits, then calls clean_files."""
    if post.status == "live":
        tags.count(db, post, -1)
        post.booru.post_count = func.max(Booru.post_count - 1, 0)
    post.status, post.reason, post.description, post.source, post.updated_at = "removed", reason[:500], "", "", utcnow()
    post.score = post.up_votes = post.down_votes = post.fav_count = 0
    db.flush()
    for statement in (delete(PostTag).where(PostTag.post_id == post.id), delete(Favourite).where(Favourite.post_id == post.id),
                      delete(Vote).where(Vote.post_id == post.id),
                      update(Flag).where(Flag.post_id == post.id, Flag.open).values(open=False, outcome="removed", resolved_at=utcnow()),
                      delete(CommentVote).where(CommentVote.comment_id.in_(select(Comment.id).where(Comment.post_id == post.id))),
                      update(Comment).where(Comment.post_id == post.id).values(status="removed", text="", up_votes=0, down_votes=0),
                      update(Report).where(Report.post_id == post.id).values(open=False)):
        db.execute(statement)
    if post.booru.local:
        db.info.setdefault("files", []).append((post.sha256, post.ext))
    else:
        files.thumb_path(post.thumb_key).unlink(missing_ok=True)


def clean_files(db: Session) -> None:
    """Delete the files of removed posts that nothing else shows. Call it after committing."""
    for sha256, ext in db.info.pop("files", []):
        if not in_use(db, sha256):
            files.delete(sha256, ext)


def in_use(db: Session, sha256: str) -> bool:
    return (db.scalar(select(Post.id).where(Post.sha256 == sha256, Post.status != "removed").limit(1)) is not None
            or db.scalar(select(Proposal.id).where(Proposal.file.startswith(sha256)).limit(1)) is not None)


def _own_from_here(db: Session, user: User, post: Post) -> bool:
    """Whether someone here uploaded this to a booru elsewhere."""
    return user.local and not post.booru.local and db.scalar(select(Proposal.id).where(
        Proposal.post_id == post.id, Proposal.kind == "upload", Proposal.author_id == user.id)) is not None


def can_remove(db: Session, user: User | None, post: Post) -> bool:
    if user is None:
        return False
    return (user.is_admin or boorus.moderates(db, user, post.booru) or _own_from_here(db, user, post)
            or (post.booru.local and post.uploader_id == user.id))


def remove(db: Session, user: User, post: Post, reason: str = "", ban: str = "", quiet: bool = False, tell: bool = True,
           counts: bool = True) -> None:
    """`ban`: "booru" or "server", to keep the picture from coming back. `quiet`: the caller logs it. `tell`: the
    uploader is told, if a moderator did it. `counts`: against the uploader's standing in the booru."""
    from .ap import outbound
    booru = post.booru
    if not can_remove(db, user, post):
        raise ServiceError("Only the uploader and this booru's moderators can do that.", 403)
    if post.status == "removed":
        return
    if not booru.local and _own_from_here(db, user, post):
        outbound.send_removal(db, user, post)                # its server has to do it, and will tell us
        if not user.is_admin:
            db.commit()
            outbound.wake()
            return
    if not (boorus.moderates(db, user, booru) or user.is_admin):
        ban = ""
    if ban and (not user.is_admin or ban != "server"):
        ban = "booru"
    if ban and not is_banned(db, post.sha256, None if ban == "server" else booru):
        db.add(BannedFile(sha256=post.sha256, booru_id=None if ban == "server" else booru.id, user_id=user.id, post_id=post.id,
                          reason=clean_text(reason, 300)))
    held, reason = post.status == "held", clean_text(reason, 500)
    post.taken_down = counts and post.uploader_id != user.id
    _remove_one(db, post, reason or ("Removed by the uploader." if post.uploader_id == user.id else "Removed by a moderator."))
    if tell:
        from . import notices
        notices.tell(db, post, user, reason, held)
    if held:
        proposal = db.scalar(select(Proposal).where(Proposal.post_id == post.id, Proposal.kind == "upload"))
        if proposal is not None:
            proposal.status, proposal.note = "refused", reason or "A moderator didn't approve it."
            outbound.answer(db, proposal)
    if post.uploader_id != user.id and not quiet:
        boorus.log(db, booru if booru.local else None, user,
                   f"{'turned down' if held else 'removed'} post {post.number}{'' if booru.local else f' of {booru.address}'}"
                   + (f": {reason}" if reason else ""))
    if ban == "server":
        for other in db.scalars(select(Post).where(Post.sha256 == post.sha256, Post.status != "removed")).all():
            _remove_one(db, other, "This picture is banned from the server.")
    db.commit()
    clean_files(db)
    outbound.wake()


def _remove_one(db: Session, post: Post, reason: str) -> None:
    from .ap import outbound
    was_live = post.status == "live"
    drop(db, post, reason)
    if not post.booru.local:
        post.reason = "admin"                                # so that its server can't put it back here
    elif was_live:
        outbound.announce_removal(db, post)


# ---- favourites ----------------------------------------------------------------------------------------------


def is_favourite(db: Session, user: User | None, post: Post) -> bool:
    return user is not None and db.get(Favourite, (user.id, post.id)) is not None


def favourite(db: Session, user: User, post: Post, activity_id: str | None = None) -> None:
    from .ap import outbound
    if post.status != "live" or db.get(Favourite, (user.id, post.id)) is not None:
        return
    boorus.may_take_part(db, user, post.booru)
    if user.local and not post.booru.local:
        activity_id = urls.new_activity("like")
        outbound.send_like(db, user, post, activity_id)
    db.add(Favourite(user_id=user.id, post_id=post.id, activity_id=activity_id))
    post.fav_count = Post.fav_count + 1
    db.commit()
    outbound.wake()


def unfavourite(db: Session, user: User, post: Post) -> None:
    from .ap import outbound
    row = db.get(Favourite, (user.id, post.id))
    if row is None:
        return
    if user.local and not post.booru.local:
        outbound.send_like(db, user, post, row.activity_id, undo=True)
    db.delete(row)
    post.fav_count = func.max(Post.fav_count - 1, 0)
    db.commit()
    outbound.wake()


def drop_favourites(db: Session, user: User) -> None:
    mine = select(Favourite.post_id).where(Favourite.user_id == user.id)
    db.execute(update(Post).where(Post.id.in_(mine)).values(fav_count=func.max(Post.fav_count - 1, 0))
               .execution_options(synchronize_session=False))
    db.execute(delete(Favourite).where(Favourite.user_id == user.id))
    for value, column in ((1, "up_votes"), (-1, "down_votes")):
        theirs = select(Vote.post_id).where(Vote.user_id == user.id, Vote.value == value)
        db.execute(update(Post).where(Post.id.in_(theirs)).values({column: func.max(getattr(Post, column) - 1, 0),
                                                                    "score": Post.score - value})
                   .execution_options(synchronize_session=False))
        theirs = select(CommentVote.comment_id).where(CommentVote.user_id == user.id, CommentVote.value == value)
        db.execute(update(Comment).where(Comment.id.in_(theirs)).values({column: func.max(getattr(Comment, column) - 1, 0)})
                   .execution_options(synchronize_session=False))
    db.execute(delete(Vote).where(Vote.user_id == user.id))
    db.execute(delete(CommentVote).where(CommentVote.user_id == user.id))


# ---- votes ----------------------------------------------------------------------------------------------------


def vote_of(db: Session, user: User | None, post: Post) -> int:
    row = db.get(Vote, (user.id, post.id)) if user is not None else None
    return row.value if row else 0


def may_vote(booru: Booru, user: User | None) -> bool:
    """Whether to offer the buttons. A booru may count only votes from its own server."""
    return user is not None and (booru.remote_votes or (booru.local and user.local))


def vote(db: Session, user: User, post: Post, value: int, when: datetime | None = None) -> None:
    """1 for up, -1 for down, 0 to take a vote back. A vote on a post elsewhere is sent to its home server, which has the
    last word; the copy here counts it at once. `when`: for a vote from elsewhere, when it was made, so that one which
    arrives late can't undo a newer one."""
    from .ap import outbound
    if value not in (-1, 0, 1):
        raise ServiceError("A vote is up (1), down (-1) or none (0).")
    if post.status != "live":
        raise ServiceError("This post isn't shown, so it can't be voted on.")
    booru = post.booru
    if not booru.remote_votes and not (booru.local and user.local):
        raise ServiceError("This booru only counts votes from people on its own server.", 403)
    boorus.may_take_part(db, user, booru)
    row = db.get(Vote, (user.id, post.id))
    old = row.value if row else 0
    if row is not None and when is not None and row.created_at > when:
        return
    if old == value:
        return
    if wait := ratelimit.votes.wait((user.id,)):
        raise ServiceError(f"That's many votes in a short time. Try again in {ratelimit.minutes(wait)}.", 429, wait)
    ratelimit.votes.count((user.id,))
    if row is None:
        db.add(Vote(user_id=user.id, post_id=post.id, value=value, created_at=when or utcnow()))
    elif value == 0:
        db.delete(row)
    else:
        row.value, row.created_at = value, when or utcnow()
    post.up_votes = Post.up_votes + (value == 1) - (old == 1)
    post.down_votes = Post.down_votes + (value == -1) - (old == -1)
    post.score = Post.score + value - old
    if user.local and not booru.local:
        outbound.send_vote(db, user, booru, post.ap_id, value)
    db.commit()
    outbound.wake()


def history(db: Session, post: Post) -> list[TagChange]:
    return list(db.scalars(select(TagChange).where(TagChange.post_id == post.id).order_by(TagChange.id.desc()).limit(200)))


def waiting(db: Session, booru: Booru) -> list[Post]:
    return list(db.scalars(select(Post).where(Post.booru_id == booru.id, Post.status == "held").order_by(Post.id)))
