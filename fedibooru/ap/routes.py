"""Addresses other servers use. Those shared with people's browsers (/b/…, /u/…) are in web/routes.py."""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from .. import __version__, files, urls
from ..accounts import instance_keys
from ..config import settings
from ..db import SessionLocal
from ..models import Booru, Comment, Follow, Post, Proposal, User
from . import CONTENT_TYPE, id_of, iso, serialize
from .inbox import Ignored, handle
from .remote import FetchError, fetch, find_actor, get_actor, heard_from, is_blocked
from .signatures import SignatureError, verify_request

log = logging.getLogger("fedibooru.inbox")
router = APIRouter()

MAX_BODY = 2_000_000
PAGE_SIZE = 50


class APResponse(JSONResponse):
    media_type = CONTENT_TYPE


def ap(obj: dict, status: int = 200) -> APResponse:
    return APResponse(serialize.with_context(obj), status_code=status, headers={"Vary": "Accept"})


def tombstone(ap_id: str) -> APResponse:
    return ap({"id": ap_id, "type": "Tombstone"}, 410)


# ---- finding things ---------------------------------------------------------------------------------


@router.get("/.well-known/webfinger")
def webfinger(resource: str = ""):
    name = ""
    if resource.startswith("acct:"):
        name, _, domain = resource[5:].lstrip("@!").rpartition("@")
        if domain.lower() != settings.domain:
            raise HTTPException(404, "Not on this server")
    elif urls.is_local(resource):
        name = resource.rstrip("/").rsplit("/", 1)[-1]
    name = name.lower()
    with SessionLocal() as db:
        if name == "actor":                   # the server itself. Mastodon looks it up before it answers what we ask
            ap_id = urls.instance_actor()
        else:
            target = (db.scalar(select(User).where(User.local, User.username == name, User.deleted.is_(False)))
                      or db.scalar(select(Booru).where(Booru.local, Booru.name == name, Booru.deleted.is_(False))))
            if target is None:
                raise HTTPException(404, "Nobody here by that name")
            ap_id = target.ap_id
        return JSONResponse({
            "subject": f"acct:{name}@{settings.domain}", "aliases": [ap_id],
            "links": [{"rel": "http://webfinger.net/rel/profile-page", "type": "text/html", "href": ap_id},
                      {"rel": "self", "type": CONTENT_TYPE, "href": ap_id}],
        }, media_type="application/jrd+json")


@router.get("/.well-known/nodeinfo")
def nodeinfo_links():
    return {"links": [{"rel": "http://nodeinfo.diaspora.software/ns/schema/2.1", "href": f"{urls.base()}/nodeinfo/2.1"}]}


@router.get("/nodeinfo/2.1")
def nodeinfo():
    with SessionLocal() as db:
        def count(*where):
            return db.scalar(select(func.count()).where(*where)) or 0
        people = count(User.local, User.is_bot.is_(False), User.deleted.is_(False))
        here = select(Booru.id).where(Booru.local, Booru.deleted.is_(False))
        pictures = count(Post.booru_id.in_(here), Post.status == "live")
        n_boorus = count(Booru.local, Booru.deleted.is_(False))
    return {"version": "2.1", "software": {"name": "fedibooru", "version": __version__}, "protocols": ["activitypub"],
            "services": {"inbound": [], "outbound": []}, "openRegistrations": settings.open_signups,
            "usage": {"users": {"total": people}, "localPosts": pictures},
            "metadata": {"nodeName": settings.name, "boorus": n_boorus, "maxRating": settings.max_rating}}


@router.get("/actor")
def server_actor():
    with SessionLocal() as db:
        return ap(serialize.instance_actor(instance_keys(db)[1]))


# ---- boorus -----------------------------------------------------------------------------------------------


def _booru(db, name: str) -> Booru:
    booru = db.scalar(select(Booru).where(Booru.local, Booru.name == name))
    if booru is None:
        raise HTTPException(404, "There's no such booru here")
    if booru.deleted:
        raise HTTPException(410, "This booru has been deleted")
    return booru


def _posts(db, booru: Booru, page: int | None, size: int) -> tuple[list[Post], int]:
    where = (Post.booru_id == booru.id, Post.status == "live")
    total = db.scalar(select(func.count()).select_from(Post).where(*where)) or 0
    rows = db.scalars(select(Post).where(*where).order_by(Post.sort.desc()).limit(size)
                      .offset(size * (max(page, 1) - 1))) if page else []
    return list(rows), total


@router.get("/ap/b/{name}/posts")
def booru_posts(name: str, page: int | None = None):
    """Every post in full, the newest first."""
    with SessionLocal() as db:
        booru = _booru(db, name)
        rows, total = _posts(db, booru, page, PAGE_SIZE)
        return APResponse(serialize.collection(booru.posts_url, [serialize.post_object(db, p) for p in rows], total, page, PAGE_SIZE))


@router.get("/ap/b/{name}/outbox")
def booru_outbox(name: str, page: int | None = None):
    with SessionLocal() as db:
        booru = _booru(db, name)
        rows, total = _posts(db, booru, page, 20)
        items = [{"id": f"{p.ap_id}#announce", "type": "Announce", "actor": booru.ap_id, "published": iso(p.published_at),
                  "to": ["https://www.w3.org/ns/activitystreams#Public"], "object": p.ap_id} for p in rows]
        return APResponse(serialize.collection(f"{urls.base()}/ap/b/{name}/outbox", items, total, page, 20))


@router.get("/ap/b/{name}/followers")
def booru_followers(name: str):
    """How many, but not who."""
    with SessionLocal() as db:
        booru = _booru(db, name)
        n = db.scalar(select(func.count()).select_from(Follow).where(Follow.booru_id == booru.id, Follow.accepted)) or 0
        return ap({"id": booru.followers_url, "type": "OrderedCollection", "totalItems": n, "orderedItems": []})


@router.get("/ap/u/{name}/outbox")
def user_outbox(name: str):
    return ap({"id": f"{urls.base()}/ap/u/{name}/outbox", "type": "OrderedCollection", "totalItems": 0, "orderedItems": []})


@router.get("/proposal/{token}/file")
def offered_file(token: str):
    """A picture on its way to a booru elsewhere. Only that booru's server has been told this address."""
    with SessionLocal() as db:
        row = db.scalar(select(Proposal).where(Proposal.ap_id == f"{urls.base()}/proposal/{token}", Proposal.file.is_not(None)))
        if row is None:
            raise HTTPException(404, "Not here any more")
        sha256, _, ext = row.file.partition(".")
    return FileResponse(files.path(sha256, ext), media_type=files.MEDIA_TYPES[ext])


def comment_response(comment: Comment) -> Response:
    if comment.status in ("removed", "refused") or comment.author is None or comment.author.deleted:
        return tombstone(comment.ap_id)
    return ap(serialize.comment_object(comment))


# ---- inboxes ----------------------------------------------------------------------------------------------------


def _key_owner(db, key_id: str, refresh: bool) -> User | Booru:
    ap_id = key_id.split("#", 1)[0]
    actor = find_actor(db, ap_id)
    if actor is not None and actor.public_key_pem and not refresh:
        return actor
    try:
        return get_actor(db, ap_id, refresh=True)
    except FetchError:
        owner = id_of(fetch(db, key_id).get("owner"))        # some servers give keys an address of their own
        if not owner or urls.host_of(owner) != urls.host_of(key_id):
            raise
        return get_actor(db, owner, refresh=True)


def _receive(method: str, path: str, headers, body: bytes, activity: dict) -> int:
    actor_id = id_of(activity.get("actor"))
    if not actor_id:
        return 400
    for attempt in range(3):
        with SessionLocal() as db:
            try:
                return _receive_once(db, method, path, headers, body, activity, actor_id)
            except IntegrityError:
                # The same thing arrived twice at once, and the other one was first. Look again.
                db.rollback()
                if attempt == 2:
                    raise
    return 500


def _receive_once(db, method: str, path: str, headers, body: bytes, activity: dict, actor_id: str) -> int:
    if is_blocked(db, actor_id):
        return 403
    if activity.get("type") == "Delete" and id_of(activity.get("object")) == actor_id and find_actor(db, actor_id) is None:
        return 202                        # an account we never heard of; its key is gone too
    owner: list[User | Booru] = []

    def key(key_id: str, refresh: bool) -> str | None:
        try:
            owner[:] = [_key_owner(db, key_id, refresh)]
            db.commit()
            return owner[0].public_key_pem
        except FetchError as e:
            log.info("can't get the key %s: %s", key_id, e)
            return None
    try:
        verify_request(method, path, headers, body, key)
    except SignatureError as e:
        log.info("turned away a message from %s: %s", actor_id, e)
        return 401
    if owner[0].local:
        return 400
    heard_from(actor_id)
    try:
        handle(db, activity, owner[0])
    except Ignored as e:
        db.rollback()
        log.info("ignored %s from %s: %s", activity.get("type"), actor_id, e)
        return e.status
    except FetchError as e:
        db.rollback()
        log.info("couldn't use %s from %s: %s", activity.get("type"), actor_id, e)
    return 202


async def inbox(request: Request) -> Response:
    if settings.federation_paused:                # an admin paused it: senders keep it and try again later
        return Response("paused for now", status_code=503, headers={"Retry-After": "3600"})
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            return Response(status_code=413)
    try:
        activity = json.loads(body)
    except ValueError:
        return Response("not JSON", status_code=400)
    if not isinstance(activity, dict):
        return Response("not an object", status_code=400)
    path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return Response(status_code=await run_in_threadpool(_receive, request.method, path, request.headers, body, activity))


for _path in ("/inbox", "/ap/u/{name}/inbox", "/ap/b/{name}/inbox"):
    router.add_api_route(_path, inbox, methods=["POST"])
