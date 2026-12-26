"""A Danbooru-style API, so that booru apps (Grabber, gallery-dl, Hydrus and others) can read Fedibooru. Point an app at a
booru's address, such as https://fedibooru.net/b/giko, and choose Danbooru: it finds posts.json and the rest under it.
The server's own address gives every booru at once, with posts known by their ids on this server.

Without a key, an app sees what a visitor sees. With `login` and `api_key` (or HTTP Basic, the same two), it sees what
that person has chosen to see, and can upload, change tags, vote, favourite, comment, flag and make pools as them.
Keys are made on the settings page. Writing takes Danbooru's shapes: a form with post[tag_string]=..., or JSON such as
{"post": {"tag_string": ...}}."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import comments, files, flags, pools, posts, search, tags, urls
from ..config import settings
from ..db import get_db
from ..errors import ServiceError
from ..models import Booru, Comment, Flag, Pool, PoolPost, Post, PostTag, Proposal, Tag, User
from .routes import booru_at, post_at

router = APIRouter()

LETTERS = {"safe": "g", "questionable": "s", "explicit": "e"}       # Danbooru: general, sensitive, explicit
RATING_WORDS = {"g": "safe", "general": "safe", "safe": "safe", "s": "questionable", "sensitive": "questionable",
                "q": "questionable", "questionable": "questionable", "e": "explicit", "explicit": "explicit"}
CATEGORY = {"general": 0, "artist": 1, "series": 3, "character": 4, "meta": 5}
MOST = 200


def make_key(db: Session, user: User) -> str:
    """A new key for booru apps; the old one stops working. Only its hash is kept."""
    key = secrets.token_urlsafe(24)
    user.api_key_hash = hashlib.sha256(key.encode()).hexdigest()
    db.commit()
    return key


def api_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    login, key = request.query_params.get("login"), request.query_params.get("api_key")
    auth = request.headers.get("authorization", "")
    if not (login and key) and auth.lower().startswith("basic "):
        try:
            login, _, key = base64.b64decode(auth[6:]).decode().partition(":")
        except ValueError:
            login = key = None
    if not (login and key):
        return None
    user = db.scalar(select(User).where(User.local, func.lower(User.username) == login.lower()))
    if (user is None or user.deleted or user.suspended or not user.api_key_hash
            or not hmac.compare_digest(user.api_key_hash, hashlib.sha256(key.encode()).hexdigest())):
        raise HTTPException(401, "That login and API key don't go together.")
    return user


def _query(text: str) -> str:
    """Danbooru's words, as Fedibooru says them: rating:g is rating:safe."""
    out = []
    for word in (text or "").split():
        sign = word[0] if word[0] in "-~" else ""
        name, colon, value = word[len(sign):].partition(":")
        if colon and name.lower() == "rating" and value.lower() in RATING_WORDS:
            word = f"{sign}rating:{RATING_WORDS[value.lower()]}"
        out.append(word)
    return " ".join(out)


def _iso(dt) -> str:
    return dt.replace(tzinfo=timezone.utc).isoformat(timespec="milliseconds") if dt else None


def _absolute(request: Request, src: str) -> str:
    return src if src.startswith(("http://", "https://")) else urls.base() + src


def _posts_json(request: Request, db: Session, found: list[Post], site_wide: bool) -> list[dict]:
    if not found:
        return []
    ids = [p.id for p in found]
    names: dict[int, list[Tag]] = {i: [] for i in ids}
    for post_id, tag in db.execute(select(PostTag.post_id, Tag).join(Tag, PostTag.tag_id == Tag.id).where(PostTag.post_id.in_(ids))):
        names[post_id].append(tag)
    parents = {p.id: p for p in db.scalars(select(Post).where(Post.id.in_([p.parent_id for p in found if p.parent_id]),
                                                              Post.status != "removed"))}
    with_children = set(db.scalars(select(Post.parent_id).where(Post.parent_id.in_(ids), Post.status == "live")))
    in_pools: dict[int, list[int]] = {}
    for pool_id, post_id in db.execute(select(PoolPost.pool_id, PoolPost.post_id).where(PoolPost.post_id.in_(ids))):
        in_pools.setdefault(post_id, []).append(pool_id)
    flagged = set(db.scalars(select(Flag.post_id).where(Flag.post_id.in_(ids), Flag.open)))
    changed = False
    out = []
    for p in found:
        if p.md5 is None and p.booru.local and files.path(p.sha256, p.ext).exists():      # made before md5s were kept
            p.md5, changed = hashlib.md5(files.path(p.sha256, p.ext).read_bytes()).hexdigest(), True
        mine = sorted(names[p.id], key=lambda t: t.name)
        by = {kind: " ".join(t.name for t in mine if t.type == kind) for kind in CATEGORY}
        parent = parents.get(p.parent_id) if p.parent_id else None
        file_url = _absolute(request, p.file_src)
        out.append({
            "id": p.id if site_wide else p.number, "created_at": _iso(p.published_at), "updated_at": _iso(p.updated_at),
            "uploader_id": p.uploader_id, "uploader_name": p.uploader.username if p.uploader and not p.uploader.deleted else None,
            "score": p.score, "up_score": p.up_votes, "down_score": -p.down_votes, "fav_count": p.fav_count, "source": p.source,
            "md5": p.md5, "sha256": p.sha256, "rating": LETTERS.get(p.rating, "s"), "image_width": p.width,
            "image_height": p.height, "file_ext": p.ext, "file_size": p.size, "file_url": file_url,
            "large_file_url": file_url, "preview_file_url": _absolute(request, p.thumb_src),
            "tag_string": " ".join(t.name for t in mine), "tag_count": len(mine),
            "tag_string_general": by["general"], "tag_string_artist": by["artist"], "tag_string_character": by["character"],
            "tag_string_copyright": by["series"], "tag_string_meta": by["meta"],
            "tag_count_general": len(by["general"].split()), "tag_count_artist": len(by["artist"].split()),
            "tag_count_character": len(by["character"].split()), "tag_count_copyright": len(by["series"].split()),
            "tag_count_meta": len(by["meta"].split()),
            "parent_id": (parent.id if site_wide else parent.number) if parent else None,
            "has_children": p.id in with_children, "has_active_children": p.id in with_children,
            "pool_string": " ".join(f"pool:{i}" for i in in_pools.get(p.id, [])),
            "is_pending": p.status == "held", "is_deleted": False, "is_flagged": p.id in flagged, "is_banned": False,
            "booru": p.booru.address, "post_url": _absolute(request, p.path),
        })
    if changed:
        db.commit()
    return out


def _page(request: Request) -> tuple[int, int, int | None, int | None]:
    """limit, page, and Danbooru's b123 (before id 123) or a123 (after)."""
    try:
        limit = min(max(int(request.query_params.get("limit") or 20), 1), MOST)
    except ValueError:
        limit = 20
    page = (request.query_params.get("page") or "1").strip()
    if page[:1] in "ab" and page[1:].isdigit():
        return limit, 1, int(page[1:]) if page[0] == "b" else None, int(page[1:]) if page[0] == "a" else None
    return limit, min(max(int(page) if page.isdigit() else 1, 1), 1000), None, None


def _find(request: Request, db: Session, booru: Booru | None, user: User | None) -> list[Post]:
    limit, page, before, after = _page(request)
    ids = search.build(db, search.parse(_query(request.query_params.get("tags", ""))), booru, user)
    if ids is None:
        return []
    key = Post.number if booru is not None else Post.id
    if before is not None:
        ids = ids.where(key < before)
    if after is not None:
        ids = ids.where(key > after).order_by(None).order_by(key.asc())
    found = list(db.scalars(ids.limit(limit).offset(limit * (page - 1))))
    rows = {p.id: p for p in db.scalars(select(Post).where(Post.id.in_(found)))}
    return [rows[i] for i in found if i in rows]


def _one(db: Session, booru: Booru | None, number: int, user: User | None) -> Post:
    post = (db.scalar(select(Post).where(Post.booru_id == booru.id, Post.number == number)) if booru is not None
            else db.get(Post, number))
    if (post is None or post.status != "live" or post.rating not in search.seen_by(user)
            or (booru is None and (post.booru.deleted or not post.booru.listed))):
        raise HTTPException(404, "There's no such post")
    return post


def _tags_json(request: Request, db: Session, booru: Booru | None) -> list[dict]:
    limit, page, _, _ = _page(request)
    q = request.query_params
    match = (q.get("search[name_matches]") or q.get("name_matches") or q.get("search[name]") or q.get("name") or "").lower()
    order = q.get("search[order]") or q.get("order") or "count"
    query = select(Tag.name, func.min(Tag.type), func.sum(Tag.count).label("n"), func.min(Tag.id).label("first"))
    if booru is not None:
        query = query.where(Tag.booru_id == booru.id)
    else:
        query = query.where(Tag.booru_id.in_(select(Booru.id).where(Booru.deleted.is_(False), Booru.listed)))
    if q.get("search[hide_empty]", "yes") not in ("no", "false"):
        query = query.where(Tag.count > 0)
    if match:
        if "*" in match:
            like = match.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_").replace("*", "%")
            query = query.where(Tag.name.like(like, escape="\\"))
        else:
            query = query.where(Tag.name.in_([tags.clean_name(n) for n in match.split(",")]))
    if kind := q.get("search[category]"):
        types = [t for t, n in CATEGORY.items() if str(n) in kind.split(",")]
        query = query.where(Tag.type.in_(types))
    sort = {"name": Tag.name.asc(), "date": func.min(Tag.id).desc()}.get(order, func.sum(Tag.count).desc())
    rows = db.execute(query.group_by(Tag.name).order_by(sort, Tag.name).limit(limit).offset(limit * (page - 1))).all()
    return [{"id": first, "name": n, "post_count": c, "category": CATEGORY.get(t, 0), "is_deprecated": False}
            for n, t, c, first in rows]


def _pool_json(db: Session, pool: Pool, user: User | None, site_wide: bool) -> dict:
    found = pools.posts_in(db, pool, search.seen_by(user))
    return {"id": pool.id, "name": pool.name, "description": pool.description, "post_ids": [p.id if site_wide else p.number for p in found],
            "post_count": len(found), "category": "series", "is_active": True, "is_deleted": False,
            "created_at": _iso(pool.created_at), "updated_at": _iso(pool.updated_at)}


def _booru(request: Request, db: Session, handle: str, user: User | None) -> Booru:
    try:
        return booru_at(request, db, user, handle)
    except ServiceError as e:
        raise HTTPException(e.status, e.message) from None


# ---- the routes, for one booru and for every booru ------------------------------------------------------


@router.get("/b/{handle}/posts.json")
def booru_posts(request: Request, handle: str, user: User | None = Depends(api_user), db: Session = Depends(get_db)):
    booru = _booru(request, db, handle, user)
    return JSONResponse(_posts_json(request, db, _find(request, db, booru, user), False))


@router.get("/posts.json")
def all_posts(request: Request, user: User | None = Depends(api_user), db: Session = Depends(get_db)):
    return JSONResponse(_posts_json(request, db, _find(request, db, None, user), True))


@router.get("/b/{handle}/posts/{number:int}.json")
def booru_post(request: Request, handle: str, number: int, user: User | None = Depends(api_user), db: Session = Depends(get_db)):
    booru = _booru(request, db, handle, user)
    return JSONResponse(_posts_json(request, db, [_one(db, booru, number, user)], False)[0])


@router.get("/posts/{post_id:int}.json")
def one_post(request: Request, post_id: int, user: User | None = Depends(api_user), db: Session = Depends(get_db)):
    return JSONResponse(_posts_json(request, db, [_one(db, None, post_id, user)], True)[0])


@router.get("/b/{handle}/counts/posts.json")
def booru_count(request: Request, handle: str, user: User | None = Depends(api_user), db: Session = Depends(get_db)):
    booru = _booru(request, db, handle, user)
    return {"counts": {"posts": search.find(db, _query(request.query_params.get("tags", "")), booru, user, 1, 1)[1]}}


@router.get("/counts/posts.json")
def all_count(request: Request, user: User | None = Depends(api_user), db: Session = Depends(get_db)):
    return {"counts": {"posts": search.find(db, _query(request.query_params.get("tags", "")), None, user, 1, 1)[1]}}


@router.get("/b/{handle}/tags.json")
def booru_tags(request: Request, handle: str, db: Session = Depends(get_db)):
    return JSONResponse(_tags_json(request, db, _booru(request, db, handle, None)))


@router.get("/tags.json")
def all_tags(request: Request, db: Session = Depends(get_db)):
    return JSONResponse(_tags_json(request, db, None))


@router.get("/b/{handle}/autocomplete.json")
def booru_autocomplete(request: Request, handle: str, db: Session = Depends(get_db)):
    booru = _booru(request, db, handle, None)
    text = request.query_params.get("search[query]") or request.query_params.get("query") or ""
    return JSONResponse([{"type": "tag-word", "label": t["name"].replace("_", " "), "value": t["name"], "category": CATEGORY.get(t["type"], 0),
                          "post_count": t["count"], **({"antecedent": t["alias"]} if t.get("alias") else {})}
                         for t in tags.suggest(db, booru, text[:100], 10)])


@router.get("/b/{handle}/pools.json")
def booru_pools(request: Request, handle: str, user: User | None = Depends(api_user), db: Session = Depends(get_db)):
    booru = _booru(request, db, handle, user)
    limit, page, _, _ = _page(request)
    name = (request.query_params.get("search[name_matches]") or "").lower().replace("_", " ").strip("*")
    rows = [p for p, _ in pools.listed(db, booru) if not name or name in p.name.lower()]
    return JSONResponse([_pool_json(db, p, user, False) for p in rows[limit * (page - 1):limit * page]])


@router.get("/b/{handle}/pools/{pool_id:int}.json")
def booru_pool(request: Request, handle: str, pool_id: int, user: User | None = Depends(api_user), db: Session = Depends(get_db)):
    booru = _booru(request, db, handle, user)
    try:
        pool = pools.get(db, booru, pool_id)
    except ServiceError as e:
        raise HTTPException(e.status, e.message) from None
    return JSONResponse(_pool_json(db, pool, user, False))


# ---- writing: a key is needed --------------------------------------------------------------------------------


def _flatten(value, key: str, out: dict) -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            _flatten(v, f"{key}[{k}]" if key else str(k), out)
    elif isinstance(value, list):
        out[f"{key}[]"] = [str(v) for v in value]
    elif value is not None:
        out[key] = value if isinstance(value, str) else str(value).lower() if isinstance(value, bool) else str(value)


async def _params(request: Request) -> dict:
    """What was sent, as flat Danbooru names: post[tag_string], pool[post_ids][] (a list) and so on."""
    out: dict = {}
    for k, v in request.query_params.multi_items():
        out.setdefault(k, []).append(v) if k.endswith("[]") else out.__setitem__(k, v)
    kind = request.headers.get("content-type", "")
    if "json" in kind:
        try:
            body = await request.json()
        except ValueError:
            raise ServiceError("That JSON can't be read.") from None
        if isinstance(body, dict):
            _flatten(body, "", out)
    elif "form" in kind:
        form = await request.form()
        for k, v in form.multi_items():
            out.setdefault(k, []).append(v) if k.endswith("[]") else out.__setitem__(k, v)
    return out


def _first(params: dict, *names: str, default=None):
    for name in names:
        if params.get(name) not in (None, ""):
            return params[name]
    return default


def _writer(user: User | None) -> User:
    if user is None:
        raise ServiceError("Give your login and API key, made on your settings page, to change things.", 401)
    return user


def _rating(value: str | None) -> str:
    return RATING_WORDS.get((value or "").strip().lower(), "")


def _number(value, what: str) -> int:
    text = str(value or "").strip()
    if not text.isdigit() or len(text) > 12:
        raise ServiceError(f"Give the {what}'s number.")
    return int(text)


def _comment_json(c: Comment) -> dict:
    return {"id": c.id, "post_id": c.post.number, "body": c.text, "creator_id": c.author_id,
            "creator_name": c.author.username if c.author else None, "created_at": _iso(c.published_at),
            "is_deleted": c.status == "removed", "is_pending": c.status == "held",
            "score": c.score, "up_score": c.up_votes, "down_score": -c.down_votes}


def _flag_json(f: Flag) -> dict:
    return {"id": f.id, "post_id": f.post.number, "reason": f.reason, "creator_id": f.user_id,
            "creator_name": f.user.username, "status": "pending" if f.open else ("succeeded" if f.outcome == "removed" else "rejected"),
            "created_at": _iso(f.created_at)}


@router.post("/b/{handle}/posts.json")
@router.post("/b/{handle}/uploads.json")
async def api_upload(request: Request, handle: str, user: User | None = Depends(api_user), db: Session = Depends(get_db)):
    _writer(user)
    params = await _params(request)
    picture = _first(params, "post[file]", "upload[file]", "upload[files][0]", "file")
    if isinstance(picture, list):
        picture = picture[0] if picture else None
    if not isinstance(picture, UploadFile):
        raise ServiceError("Send the file as post[file], in a multipart form. Uploading from an address isn't possible yet.")
    data = await picture.read(settings.upload_max_bytes + 1)

    def work():
        me = _writer(user)
        booru = booru_at(request, db, me, handle)
        made = posts.upload(db, me, booru, data, _first(params, "post[tag_string]", "post[tags]", "tag_string", "tags", default=""),
                            _rating(_first(params, "post[rating]", "rating")), _first(params, "post[source]", "source", default=""),
                            _first(params, "post[description]", "description", default=""))
        if isinstance(made, Proposal):
            return JSONResponse({"success": True, "message": f"On its way to {booru.domain}."}, status_code=202)
        return JSONResponse(_posts_json(request, db, [made], False)[0], status_code=201)
    return await run_in_threadpool(work)


@router.put("/b/{handle}/posts/{number:int}.json")
@router.patch("/b/{handle}/posts/{number:int}.json")
async def api_edit(request: Request, handle: str, number: int, user: User | None = Depends(api_user), db: Session = Depends(get_db)):
    params = await _params(request)

    def work():
        me = _writer(user)
        post = post_at(request, db, me, handle, number)
        now = " ".join(t.name for t in tags.of(db, post))
        wanted = _first(params, "post[tag_string]", "post[tags]", "tag_string", "tags")
        before = _first(params, "post[old_tag_string]", "old_tag_string", default=now)
        rating = _first(params, "post[rating]", "rating")
        if rating is not None and not _rating(rating):
            raise ServiceError("A rating is g, s, q or e, or safe, questionable or explicit.")
        posts.edit(db, me, post, now if wanted is None else wanted, now if wanted is None else before,
                   _rating(rating) or post.rating, _first(params, "post[source]", "source", default=post.source),
                   params.get("post[description]", params.get("description", post.description)))
        db.refresh(post)
        return _posts_json(request, db, [post], False)[0]
    return JSONResponse(await run_in_threadpool(work))


@router.delete("/b/{handle}/posts/{number:int}.json")
async def api_remove(request: Request, handle: str, number: int, user: User | None = Depends(api_user), db: Session = Depends(get_db)):
    params = await _params(request)

    def work():
        me = _writer(user)
        posts.remove(db, me, post_at(request, db, me, handle, number), _first(params, "reason", "post[reason]", default=""))
        return {"success": True}
    return JSONResponse(await run_in_threadpool(work))


def _vote_in(request: Request, params) -> int:
    score = str(_first(params, "score", default="1")).strip().lower()
    value = 0 if request.method == "DELETE" else {"1": 1, "up": 1, "-1": -1, "down": -1}.get(score)
    if value is None:
        raise ServiceError("score is 1 (up) or -1 (down).")
    return value


@router.post("/b/{handle}/comments/{comment_id:int}/votes.json")
@router.delete("/b/{handle}/comments/{comment_id:int}/votes.json")
async def api_vote_on_comment(request: Request, handle: str, comment_id: int, user: User | None = Depends(api_user),
                              db: Session = Depends(get_db)):
    params = await _params(request)

    def work():
        me = _writer(user)
        booru, comment = booru_at(request, db, me, handle), db.get(Comment, comment_id)
        if comment is None or comment.post.booru_id != booru.id or comment.status == "removed":
            raise ServiceError("There's no such comment.", 404)
        post_at(request, db, me, handle, comment.post.number)       # only on posts they may see
        comments.vote(db, me, comment, _vote_in(request, params))
        db.refresh(comment)
        return _comment_json(comment)
    return JSONResponse(await run_in_threadpool(work))


@router.post("/b/{handle}/posts/{number:int}/votes.json")
@router.delete("/b/{handle}/posts/{number:int}/votes.json")
async def api_vote(request: Request, handle: str, number: int, user: User | None = Depends(api_user), db: Session = Depends(get_db)):
    params = await _params(request)

    def work():
        me = _writer(user)
        post = post_at(request, db, me, handle, number)
        value = _vote_in(request, params)
        posts.vote(db, me, post, value)
        db.refresh(post)
        return {"post_id": post.number, "score": value, "post_score": post.score, "up_score": post.up_votes,
                "down_score": -post.down_votes}
    return JSONResponse(await run_in_threadpool(work))


@router.post("/b/{handle}/favorites.json")
async def api_favourite(request: Request, handle: str, user: User | None = Depends(api_user), db: Session = Depends(get_db)):
    params = await _params(request)

    def work():
        me = _writer(user)
        post = post_at(request, db, me, handle, _number(_first(params, "post_id", "favorite[post_id]"), "post"))
        posts.favourite(db, me, post)
        db.refresh(post)
        return JSONResponse({"post_id": post.number, "user_id": me.id, "fav_count": post.fav_count}, status_code=201)
    return await run_in_threadpool(work)


@router.delete("/b/{handle}/favorites/{number:int}.json")
async def api_unfavourite(request: Request, handle: str, number: int, user: User | None = Depends(api_user), db: Session = Depends(get_db)):
    def work():
        me = _writer(user)
        posts.unfavourite(db, me, post_at(request, db, me, handle, number))
        return {"success": True}
    return JSONResponse(await run_in_threadpool(work))


@router.post("/b/{handle}/comments.json")
async def api_comment(request: Request, handle: str, user: User | None = Depends(api_user), db: Session = Depends(get_db)):
    params = await _params(request)

    def work():
        me = _writer(user)
        post = post_at(request, db, me, handle, _number(_first(params, "comment[post_id]", "post_id"), "post"))
        made = comments.write(db, me, post, _first(params, "comment[body]", "body", default=""), None)
        return JSONResponse(_comment_json(made), status_code=201)
    return await run_in_threadpool(work)


@router.get("/b/{handle}/post_flags.json")
def api_flags(request: Request, handle: str, db: Session = Depends(get_db)):
    booru = _booru(request, db, handle, None)
    return JSONResponse([_flag_json(f) for f in flags.of_booru(db, booru)])


@router.post("/b/{handle}/post_flags.json")
async def api_flag(request: Request, handle: str, user: User | None = Depends(api_user), db: Session = Depends(get_db)):
    params = await _params(request)

    def work():
        me = _writer(user)
        post = post_at(request, db, me, handle, _number(_first(params, "post_flag[post_id]", "post_id"), "post"))
        return JSONResponse(_flag_json(flags.add(db, me, post, _first(params, "post_flag[reason]", "reason", default=""))), status_code=201)
    return await run_in_threadpool(work)


def _pool_order(params: dict) -> str | None:
    listed = params.get("pool[post_ids][]")
    if listed is not None:
        return " ".join(listed)
    return _first(params, "pool[post_ids_string]", "post_ids_string")


@router.post("/b/{handle}/pools.json")
async def api_make_pool(request: Request, handle: str, user: User | None = Depends(api_user), db: Session = Depends(get_db)):
    params = await _params(request)

    def work():
        me = _writer(user)
        booru = booru_at(request, db, me, handle)
        pool = pools.create(db, me, booru, _first(params, "pool[name]", "name", default=""),
                            _first(params, "pool[description]", "description", default=""))
        order = _pool_order(params)
        if order:
            pools.update(db, me, pool, pool.name, pool.description, order)
        return JSONResponse(_pool_json(db, pool, me, False), status_code=201)
    return await run_in_threadpool(work)


@router.put("/b/{handle}/pools/{pool_id:int}.json")
@router.patch("/b/{handle}/pools/{pool_id:int}.json")
async def api_change_pool(request: Request, handle: str, pool_id: int, user: User | None = Depends(api_user), db: Session = Depends(get_db)):
    params = await _params(request)

    def work():
        me = _writer(user)
        pool = pools.get(db, booru_at(request, db, me, handle), pool_id)
        pools.update(db, me, pool, _first(params, "pool[name]", "name", default=pool.name),
                     params.get("pool[description]", params.get("description", pool.description)), _pool_order(params))
        return _pool_json(db, pool, me, False)
    return JSONResponse(await run_in_threadpool(work))
