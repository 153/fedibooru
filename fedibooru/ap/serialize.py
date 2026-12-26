"""Things here as ActivityPub objects."""

from __future__ import annotations

import html
import re
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import tags, urls
from ..accounts import bot
from ..boorus import PROTOCOL
from ..config import settings
from ..models import Booru, Comment, Post, User
from ..text import to_html
from . import CONTEXT, PUBLIC, iso

MOST_COMMENT_VOTES = 500


def with_context(obj: dict) -> dict:
    return {"@context": CONTEXT, **obj}


def _without_empty(obj: dict) -> dict:
    return {k: v for k, v in obj.items() if v is not None}


def _key(ap_id: str, pem: str | None) -> dict:
    return {"id": f"{ap_id}#main-key", "owner": ap_id, "publicKeyPem": pem}


def instance_actor(public_key: str) -> dict:
    ap_id = urls.instance_actor()
    return {"id": ap_id, "type": "Application", "preferredUsername": "actor", "name": settings.name, "url": urls.base(),
            "inbox": urls.shared_inbox(), "outbox": f"{ap_id}/outbox", "endpoints": {"sharedInbox": urls.shared_inbox()},
            "publicKey": _key(ap_id, public_key)}


def _picture(name: str | None) -> dict | None:
    return {"type": "Image", "mediaType": "image/webp", "url": f"{urls.base()}/logo/{name}"} if name else None


def _link_value(value: str) -> str:
    if re.fullmatch(r"https?://\S+", value):
        shown = html.escape(value.split("://", 1)[1].rstrip("/"))
        return f'<a href="{html.escape(value)}" rel="me nofollow noopener" target="_blank">{shown}</a>'
    return html.escape(value)


def user_actor(user: User) -> dict:
    return _without_empty({
        "id": user.ap_id, "type": "Service" if user.is_bot else "Person", "preferredUsername": user.username,
        "name": user.display_name or user.username, "summary": to_html(user.bio) or None, "url": user.url,
        "inbox": user.inbox, "outbox": f"{urls.base()}/ap/u/{user.username}/outbox", "published": iso(user.created_at),
        "endpoints": {"sharedInbox": urls.shared_inbox()}, "publicKey": _key(user.ap_id, user.public_key_pem),
        "icon": _picture(user.avatar), "image": _picture(user.banner),
        "attachment": [{"type": "PropertyValue", "name": label, "value": _link_value(value)} for label, value in user.link_list] or None,
        "manuallyApprovesFollowers": False, "discoverable": True})


def booru_actor(booru: Booru) -> dict:
    return _without_empty({
        "id": booru.ap_id, "type": "Group", "preferredUsername": booru.name, "name": booru.title,
        "summary": to_html(booru.description) or None, "description": booru.description or None, "url": booru.url,
        "inbox": booru.inbox, "outbox": f"{urls.base()}/ap/b/{booru.name}/outbox", "followers": booru.followers_url,
        "endpoints": {"sharedInbox": urls.shared_inbox()}, "publicKey": _key(booru.ap_id, booru.public_key_pem),
        "icon": {"type": "Image", "mediaType": "image/webp", "url": f"{urls.base()}/logo/{booru.logo}"} if booru.logo else None,
        "sensitive": booru.max_rating != "safe", "postingRestrictedToMods": True, "published": iso(booru.created_at),
        "booruProtocol": PROTOCOL, "posts": booru.posts_url, "maxRating": booru.max_rating, "uploadPolicy": booru.upload_policy,
        "commentPolicy": booru.comment_policy, "maxFileBytes": settings.upload_max_bytes, "rules": booru.rules or None,
        "accent": booru.accent or None, "remoteVotes": booru.remote_votes})


def _hashtag(name: str) -> str | None:
    """A tag as other software can have it, or None if there's no such form."""
    word = re.sub(r"\W+", "_", name).strip("_")
    return word if word and not word.isdigit() else None


def credited(db: Session, post: Post) -> User:
    """Who a post comes from, for other software: it must be someone on this server (see PROTOCOL.md, section 4)."""
    return post.uploader if post.uploader is not None and post.uploader.local else bot(db)


def post_object(db: Session, post: Post) -> dict:
    booru, uploader = post.booru, post.uploader
    found = tags.of(db, post)
    about = to_html(post.description, booru.ap_id)
    if uploader is not None and not uploader.local and not uploader.deleted:
        about += f'<p>Uploaded by <a href="{html.escape(uploader.url or uploader.ap_id)}">@{html.escape(uploader.handle)}</a></p>'
    hashtags = []
    for tag in found:
        if tag.type != "meta" and (word := _hashtag(tag.name)) and len(hashtags) < 30:
            hashtags.append({"type": "Hashtag", "name": f"#{word}", "href": f"{booru.ap_id}?q={quote(tag.name)}"})
    if hashtags:
        about += "<p>" + " ".join(f'<a href="{html.escape(h["href"])}" class="mention hashtag" rel="tag">'
                                  f'{html.escape(h["name"])}</a>' for h in hashtags[:12]) + "</p>"
    return _without_empty({
        "id": post.ap_id, "type": "Note", "attributedTo": credited(db, post).ap_id, "audience": booru.ap_id,
        "to": [PUBLIC], "cc": [booru.ap_id, booru.followers_url], "url": post.ap_id, "content": about, "mediaType": "text/html",
        "published": iso(post.published_at), "updated": iso(post.updated_at) if post.updated_at > post.published_at else None,
        "sensitive": post.rating != "safe", "commentsEnabled": booru.comment_policy == "anyone",
        "attachment": [{"type": {"video": "Video", "sound": "Audio"}.get(post.kind, "Image"), "mediaType": post.media_type, "url": f"{urls.base()}{post.file_src}",
                        "name": "Tags: " + ", ".join(t.name.replace("_", " ") for t in found[:40]),
                        "width": post.width, "height": post.height}],
        "tag": hashtags,
        "number": post.number, "rating": post.rating, "booruTags": [{"name": t.name, "tagType": t.type} for t in found],
        "sourceUrl": post.source, "description": post.description, "sha256": post.sha256, "fileSize": post.size,
        "thumbnail": f"{urls.base()}/thumb/{post.id}", "uploader": uploader.ap_id if uploader and not uploader.deleted else None,
        "favourites": post.fav_count, "score": post.score, "upVotes": post.up_votes, "downVotes": post.down_votes, "tagsLocked": post.tags_locked,
        "commentVotes": [{"id": c.ap_id, "upVotes": c.up_votes, "downVotes": c.down_votes} for c in db.scalars(
            select(Comment).where(Comment.post_id == post.id, Comment.status == "shown", (Comment.up_votes > 0) | (Comment.down_votes > 0))
            .order_by(Comment.id.desc()).limit(MOST_COMMENT_VOTES))]})


def comment_object(comment: Comment) -> dict:
    post = comment.post
    return {"id": comment.ap_id, "type": "Note", "attributedTo": comment.author.ap_id, "audience": post.booru.ap_id,
            "post": post.ap_id, "inReplyTo": comment.reply_to or post.ap_id, "to": [PUBLIC], "cc": [post.booru.ap_id],
            "content": to_html(comment.text, post.booru.ap_id), "mediaType": "text/html",
            "source": {"content": comment.text, "mediaType": "text/plain"}, "booruComment": True,
            "published": iso(comment.published_at)}


def collection(ap_id: str, items: list, total: int, page: int | None, size: int) -> dict:
    """An OrderedCollection, or with `page`, that page of it. `items` are that page's."""
    if page is None:
        return with_context({"id": ap_id, "type": "OrderedCollection", "totalItems": total, "first": f"{ap_id}?page=1"})
    obj = {"id": f"{ap_id}?page={page}", "type": "OrderedCollectionPage", "partOf": ap_id, "totalItems": total,
           "orderedItems": items}
    if page * size < total:
        obj["next"] = f"{ap_id}?page={page + 1}"
    return with_context(obj)
