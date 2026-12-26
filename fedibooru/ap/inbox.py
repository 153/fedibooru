"""Handling activities from other servers. Their signature has been checked: `signer` sent this.

Everything here asks one question first: may this signer say this? Nothing is believed because of
a name or address written inside the message.
"""

from __future__ import annotations

import hashlib
import json
import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import accounts, boorus, comments, files, filters, posts, ratelimit, tags, urls
from ..errors import ServiceError
from ..models import Booru, Comment, Follow, Post, Proposal, Report, User, utcnow
from ..text import clean_text, clean_url, from_html
from . import PUBLIC, as_list, id_of, outbound, parse_time, remote, text_of

log = logging.getLogger("fedibooru.inbox")

PUBLIC_FORMS = {PUBLIC, "as:Public", "Public"}


class Ignored(Exception):
    """A message we won't act on. `status` is the HTTP answer."""

    def __init__(self, message: str, status: int = 202):
        super().__init__(message)
        self.status = status


def handle(db: Session, activity: dict, signer: User | Booru) -> None:
    if id_of(activity.get("actor")) != signer.ap_id:
        raise Ignored("signed by someone else", 403)
    kind = activity.get("type")
    if isinstance(signer, User):
        if signer.suspended:
            raise Ignored("suspended here", 403)
        work = {"Offer": _on_offer, "Create": _on_create, "Follow": _on_follow, "Undo": _on_undo, "Like": _on_like,
                "Delete": _on_delete, "Update": _on_update, "Flag": _on_flag, "BooruVote": _on_vote,
                "Dislike": _on_dislike}.get(kind)
    else:
        work = {"Accept": _on_answer, "TentativeAccept": _on_answer, "Reject": _on_answer, "Announce": _on_announce,
                "Delete": _on_delete, "Update": _on_update}.get(kind)
    if work is None:
        raise Ignored("nothing to do")
    work(db, activity, signer)
    db.commit()
    posts.clean_files(db)
    outbound.wake()


# ---- proposals to boorus here -----------------------------------------------------------------------------


def _on_offer(db: Session, activity: dict, signer: User) -> None:
    ap_id, body, target = id_of(activity), activity.get("object"), id_of(activity.get("target"))
    if not ap_id or urls.host_of(ap_id) != urls.host_of(signer.ap_id) or not isinstance(body, dict):
        raise Ignored("not a usable offer", 400)
    booru = db.scalar(select(Booru).where(Booru.ap_id == target, Booru.local))
    if booru is None:
        raise Ignored("no such booru", 404)
    known = db.scalar(select(Proposal).where(Proposal.ap_id == ap_id))
    if known is not None:                                    # sent again: perhaps the answer was lost
        if known.author_id == signer.id:
            outbound.repeat_answer(db, known)
        return
    kind = {"BooruUpload": "upload", "BooruTagChange": "tags"}.get(body.get("type"))
    if kind is None:
        raise Ignored("not something that can be offered", 400)

    def record(status: str, note: str = "", post: Post | None = None) -> Proposal:
        row = Proposal(ap_id=ap_id, kind=kind, author_id=signer.id, booru_id=booru.id, status=status, note=note,
                       body=json.dumps(body), post_id=post.id if post else None, tries=0)
        row.author, row.booru, row.post = signer, booru, post
        db.add(row)
        db.flush()
        return row

    try:
        boorus.may_upload(db, signer, booru)
        if not (ratelimit.uploads if kind == "upload" else ratelimit.tag_changes).allow((signer.id,)):
            raise ServiceError("That's a lot in a short time. Wait a few minutes, then try again.")
        if kind == "upload":
            record("fetching")                               # the worker does the rest: see take_upload
            return
        post = db.scalar(select(Post).where(Post.ap_id == id_of(body.get("post")), Post.booru_id == booru.id))
        if post is None or post.status != "live":
            raise ServiceError("That post isn't here any more.")
        details = {k: text_of(v) for k, v in {"rating": body.get("rating"), "source": body.get("sourceUrl"),
                                              "description": body.get("description")}.items() if v is not None}
        if "source" in details:
            details["source"] = clean_url(details["source"])
        if "description" in details:
            details["description"] = clean_text(details["description"], posts.MAX_DESCRIPTION)
        posts.apply(db, signer, post, remote.tag_names(body.get("addTags")), list(remote.tag_names(body.get("removeTags"))), **details)
        row = record("accepted", post=post)
    except ServiceError as e:
        db.rollback()
        row = record("refused", e.message)
    outbound.answer(db, row)


def take_upload(db: Session, row: Proposal) -> None:
    """Fetch a picture that was offered, and add it. Raises FetchError if it can't be had now."""
    body = json.loads(row.body)
    url = text_of(body.get("url"))
    if urls.host_of(url) != urls.host_of(row.author.ap_id):
        return _refuse(db, row, "The picture has to come from your own server.")
    from ..config import settings
    data = remote.fetch_picture(db, url, settings.upload_max_bytes)
    if hashlib.sha256(data).hexdigest() != body.get("sha256"):
        return _refuse(db, row, "The picture isn't the one that was described.")
    db.expire_all()                                          # things may have changed while it was being fetched
    try:
        post = posts.add(db, row.author, row.booru, files.read(data), remote.tag_names(body.get("booruTags")) or {tags.UNTAGGED: None},
                         text_of(body.get("rating")), clean_url(text_of(body.get("sourceUrl"))),
                         clean_text(text_of(body.get("description")), posts.MAX_DESCRIPTION))
    except ServiceError as e:
        db.rollback()
        return _refuse(db, row, e.message)
    row.post, row.post_id, row.status = post, post.id, "held" if post.status == "held" else "accepted"
    outbound.answer(db, row)
    db.commit()
    outbound.wake()


def _refuse(db: Session, row: Proposal, why: str) -> None:
    row.status, row.note = "refused", why
    outbound.answer(db, row)
    db.commit()
    outbound.wake()


# ---- answers to people here -----------------------------------------------------------------------------------


def _on_answer(db: Session, activity: dict, signer: Booru) -> None:
    about, kind = id_of(activity.get("object")), activity["type"]
    if about is None:
        raise Ignored("about nothing", 400)
    row = db.scalar(select(Proposal).where(Proposal.ap_id == about, Proposal.booru_id == signer.id))
    if row is not None and row.author.local:
        if row.status in ("accepted", "refused"):
            return
        row.status = {"Accept": "accepted", "TentativeAccept": "held", "Reject": "refused"}[kind]
        row.note = clean_text(text_of(activity.get("summary")), 500)
        if kind == "Accept" and isinstance(activity.get("result"), dict):
            try:
                if (post := remote.store_post(db, signer, activity["result"])) is not None:
                    row.post_id = post.id
            except remote.FetchError as e:
                log.info("an accepted proposal came back unusable: %s", e)
        if kind != "TentativeAccept" and row.file:
            sha256, _, ext = row.file.partition(".")
            row.file = None
            db.info.setdefault("files", []).append((sha256, ext))
        return
    comment = db.scalar(select(Comment).join(Post, Comment.post_id == Post.id).where(
        Comment.ap_id == about.removesuffix("#create"), Post.booru_id == signer.id))
    if comment is not None and comment.author is not None and comment.author.local:
        if comment.status in ("sending", "held"):
            comment.status = {"Accept": "shown", "TentativeAccept": "held", "Reject": "refused"}[kind]
        return
    follow = db.scalar(select(Follow).where(Follow.activity_id == about, Follow.booru_id == signer.id))
    if follow is not None:
        if kind == "Accept":
            follow.accepted = True
        elif kind == "Reject":
            db.delete(follow)


# ---- what boorus elsewhere tell us ------------------------------------------------------------------------------


def _on_announce(db: Session, activity: dict, signer: Booru) -> None:
    if not remote.has_followers(db, signer):
        raise Ignored("nobody here follows it")
    inner = activity.get("object")
    if not isinstance(inner, dict):
        ap_id = id_of(inner)
        if ap_id and ap_id.startswith(f"{signer.ap_id}/") and db.scalar(select(Post.id).where(Post.ap_id == ap_id)) is None:
            remote.store_post(db, signer, remote.fetch(db, ap_id))
        return
    kind, obj = inner.get("type"), inner.get("object")
    if kind in ("Create", "Update") and isinstance(obj, dict):
        if "booruTags" in obj:
            new = db.scalar(select(Post.id).where(Post.ap_id == id_of(obj))) is None
            if remote.store_post(db, signer, obj) is not None and new:
                signer.post_count = Booru.post_count + 1
        elif kind == "Create":
            _announced_comment(db, obj, signer)
    elif kind == "Delete" and (ap_id := id_of(obj)):
        _announced_removal(db, ap_id, signer)


def _direct_message(db: Session, obj: dict, signer: User) -> bool:
    """A message to people here, rather than a comment: not public, addressed to someone here, and not an answer to a
    post or comment here. Says whether it was one, taken or not."""
    from .. import messages
    addressed = [v for key in ("to", "cc", "bto", "bcc") for v in as_list(obj.get(key)) if isinstance(v, str)]
    if PUBLIC_FORMS.intersection(addressed) or not id_of(obj):
        return False
    local = [u for u in db.scalars(select(User).where(User.ap_id.in_(addressed[:50]), User.local)) if not u.is_bot]
    if not local or _post_answered(db, obj) is not None:
        return False
    if urls.host_of(id_of(obj)) != urls.host_of(signer.ap_id):
        raise Ignored("a message has to come from its sender's server")
    text = from_html(text_of(obj.get("content")), messages.LONGEST)
    for person in local:                                   # leave out the mention of them at the start
        for form in (f"@{person.username}@{person.domain}", f"@{person.username}"):
            if text.startswith(form):
                text = text[len(form):].lstrip()
                break
    if not text.strip():
        raise Ignored("an empty message")
    messages.receive(db, {**obj, "id": id_of(obj)}, signer, local, text, parse_time(obj.get("published")))
    return True


def _announced_comment(db: Session, obj: dict, booru: Booru) -> None:
    ap_id, author_id = id_of(obj), id_of(obj.get("attributedTo"))
    if not ap_id or not author_id:
        raise Ignored("not a usable comment")
    known = db.scalar(select(Comment).where(Comment.ap_id == ap_id))
    if known is not None:
        if known.post.booru_id == booru.id and known.status in ("sending", "held"):
            known.status = "shown"
        return
    if urls.is_local(ap_id):
        raise Ignored("there's no such comment here")
    if urls.host_of(ap_id) != urls.host_of(booru.ap_id):     # the booru can't speak for someone on another server
        obj = remote.fetch(db, ap_id)
        author_id = id_of(obj.get("attributedTo")) or ""
    post = _post_answered(db, obj)
    if post is None or post.booru_id != booru.id:
        raise Ignored("it's about a post we don't have")
    author = remote.get_actor(db, author_id)
    if not isinstance(author, User) or author.suspended or author.deleted:
        raise Ignored("its author isn't welcome here")
    remote.store_comment(db, post, obj, author, "shown")


def _announced_removal(db: Session, ap_id: str, booru: Booru) -> None:
    post = db.scalar(select(Post).where(Post.ap_id == ap_id, Post.booru_id == booru.id))
    if post is not None and post.status != "removed":
        posts.drop(db, post, "")
    comment = db.scalar(select(Comment).where(Comment.ap_id == ap_id))
    if comment is not None and comment.post.booru_id == booru.id:
        comments.clear(db, comment)


def _post_answered(db: Session, obj: dict) -> Post | None:
    """The post that a comment is on, or is an answer to a comment on."""
    about = id_of(obj.get("inReplyTo"))
    if about is None:
        return None
    return (db.scalar(select(Post).where(Post.ap_id == about))
            or db.scalar(select(Post).join(Comment, Comment.post_id == Post.id).where(Comment.ap_id == about)))


# ---- what people elsewhere do ------------------------------------------------------------------------------------


def _on_create(db: Session, activity: dict, signer: User) -> None:
    obj = activity.get("object")
    if not isinstance(obj, dict) or obj.get("type") != "Note" or id_of(obj.get("attributedTo")) != signer.ap_id:
        raise Ignored("not a comment")
    if _direct_message(db, obj, signer):
        return
    post = _post_answered(db, obj)
    if post is None or not post.booru.local:
        raise Ignored("not about a post here")
    known = db.scalar(select(Comment).where(Comment.ap_id == id_of(obj)))
    ours = obj.get("booruComment") is True
    if known is not None:
        if ours and known.author_id == signer.id:
            outbound.answer_comment(db, known)
        return
    if not PUBLIC_FORMS.intersection(v for key in ("to", "cc") for v in as_list(obj.get(key)) if isinstance(v, str)):
        raise Ignored("it isn't public")
    try:
        comments.check(db, signer, post)
        filters.refuse(db, signer, post.booru, text_of(obj.get("content")), text_of(obj.get("source", {}).get("content")
                                                                                     if isinstance(obj.get("source"), dict) else ""))
        if not ours and post.booru.comment_policy != "anyone":
            raise ServiceError("Comments from other software are turned off in this booru.")
        if not ratelimit.comments.allow((signer.id,)):
            raise ServiceError("That's many comments in a short time.")
    except ServiceError as e:
        if not ours:
            raise Ignored(e.message) from None
        outbound.refuse_comment(db, post.booru, signer, id_of(activity) or "", e.message)
        return
    comment = remote.store_comment(db, post, obj, signer, "sending")
    comments.settle(db, comment)
    if ours:
        outbound.answer_comment(db, comment)


def _on_follow(db: Session, activity: dict, signer: User) -> None:
    booru = db.scalar(select(Booru).where(Booru.ap_id == id_of(activity.get("object")), Booru.local, Booru.deleted.is_(False)))
    if booru is None:
        raise Ignored("no such booru", 404)
    if boorus.role(db, booru, signer) == "banned":
        raise Ignored("banned")
    row = boorus.following(db, signer, booru)
    if row is None:
        db.add(Follow(user_id=signer.id, booru_id=booru.id, accepted=True, activity_id=id_of(activity)))
    else:
        row.activity_id = id_of(activity)
    outbound.accept_follow(db, booru, signer, {"id": id_of(activity), "type": "Follow", "actor": signer.ap_id, "object": booru.ap_id})


def _on_undo(db: Session, activity: dict, signer: User) -> None:
    inner = activity.get("object")
    ap_id, kind = id_of(inner), inner.get("type") if isinstance(inner, dict) else None
    about = id_of(inner.get("object")) if isinstance(inner, dict) else None
    if kind == "Dislike":                                    # Lemmy taking a down vote back
        post = db.scalar(select(Post).where(Post.ap_id == about)) if about else None
        if post is not None and post.booru.local and posts.vote_of(db, signer, post) == -1:
            _voting(db, signer, post, 0, parse_time(activity.get("published")))
    comment = db.scalar(select(Comment).where(Comment.ap_id == about)) if about and kind in ("Like", "Dislike") else None
    if comment is not None and comment.post.booru.local \
            and comments.votes_of(db, signer, [comment]).get(comment.id) == (1 if kind == "Like" else -1):
        _voting(db, signer, comment, 0, parse_time(activity.get("published")))
    if kind == "Dislike":
        return
    if kind != "Like":
        for row in db.scalars(select(Follow).join(Booru, Follow.booru_id == Booru.id).where(Follow.user_id == signer.id)).all():
            if row.activity_id == ap_id or (kind == "Follow" and row.booru.ap_id == about):
                db.delete(row)
    if kind != "Follow":
        post = db.scalar(select(Post).where(Post.ap_id == about)) if about else None
        if post is not None and post.booru.local:
            posts.unfavourite(db, signer, post)


def _on_like(db: Session, activity: dict, signer: User) -> None:
    """A favourite for a post. Comments have no favourites, so there it's an up vote, as Lemmy means it."""
    post = _local_target(db, activity)
    if isinstance(post, Comment):
        return _voting(db, signer, post, 1, parse_time(activity.get("published")) or utcnow())
    try:
        posts.favourite(db, signer, post, id_of(activity))
    except ServiceError as e:
        raise Ignored(e.message) from None


def _voting(db: Session, signer: User, about: Post | Comment, value: int, when) -> None:
    try:
        (comments if isinstance(about, Comment) else posts).vote(db, signer, about, value, when)
    except ServiceError as e:
        raise Ignored(e.message) from None


def _local_target(db: Session, activity: dict) -> Post | Comment:
    """The post, or the comment on one, in a booru here."""
    about = id_of(activity.get("object"))
    if (post := db.scalar(select(Post).where(Post.ap_id == about))) is not None and post.booru.local:
        return post
    if (comment := db.scalar(select(Comment).where(Comment.ap_id == about))) is not None and comment.post.booru.local:
        return comment
    raise Ignored("not about a post or comment here")


def _on_vote(db: Session, activity: dict, signer: User) -> None:
    """Fedibooru's own: the whole vote, 1, -1 or 0. A Like stays a favourite, as Mastodon means it."""
    value = activity.get("vote")
    if type(value) is not int or value not in (-1, 0, 1):
        raise Ignored("a vote is 1, -1 or 0", 400)
    _voting(db, signer, _local_target(db, activity), value, parse_time(activity.get("published")) or utcnow())


def _on_dislike(db: Session, activity: dict, signer: User) -> None:
    """Lemmy's down vote."""
    _voting(db, signer, _local_target(db, activity), -1, parse_time(activity.get("published")) or utcnow())


def _on_delete(db: Session, activity: dict, signer: User | Booru) -> None:
    ap_id = id_of(activity.get("object"))
    if ap_id == signer.ap_id:
        if isinstance(signer, User):
            accounts.forget(db, signer)
        else:
            for post in db.scalars(select(Post).where(Post.booru_id == signer.id, Post.status != "removed")).all():
                posts.drop(db, post, "")
            signer.deleted = True
        return
    if isinstance(signer, Booru):
        return _announced_removal(db, ap_id or "", signer)
    from .. import messages
    if messages.removed_elsewhere(db, ap_id or "", signer):
        return
    comment = db.scalar(select(Comment).where(Comment.ap_id == ap_id, Comment.author_id == signer.id))
    if comment is not None and comment.post.booru.local:
        return comments.remove(db, signer, comment)
    post = db.scalar(select(Post).where(Post.ap_id == ap_id, Post.uploader_id == signer.id))
    if post is not None and post.booru.local:
        return posts.remove(db, signer, post)
    raise Ignored("nothing of theirs")


def _on_update(db: Session, activity: dict, signer: User | Booru) -> None:
    obj = activity.get("object")
    if isinstance(obj, dict) and obj.get("id") == signer.ap_id:
        remote.store_actor(db, obj)


def _on_flag(db: Session, activity: dict, signer: User) -> None:
    ids = [i for i in map(id_of, as_list(activity.get("object"))[:50]) if i]
    found = list(db.scalars(select(Post).where(Post.ap_id.in_(ids), Post.status != "removed")))
    if not found or not ratelimit.reports.allow((signer.domain,)):
        raise Ignored("not about a post here")
    for post in found:
        if post.booru.local:
            db.add(Report(post_id=post.id, kind="other", reporter_id=signer.id, text=from_html(text_of(activity.get("content")), 2000)))
