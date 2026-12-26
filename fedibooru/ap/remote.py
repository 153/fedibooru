"""Fetching things from other servers, and keeping copies of their people, boorus and posts.

An object is only ever believed if it came from the server its id is on: either fetched from
there, or in a message signed by the booru that owns it.
"""

from __future__ import annotations

import functools
import hashlib
import ipaddress
import json
import logging
import re
import socket
import threading
import time
from datetime import timedelta
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import boorus, files, posts, tags, urls
from ..accounts import instance_keys
from ..config import RATINGS, settings
from ..errors import ServiceError
from ..models import BlockedServer, Booru, Comment, Follow, Post, User, utcnow
from ..security import valid_name
from ..text import DOMAIN_RE, clean_line, clean_text, clean_url, from_html
from . import ACCEPT, as_list, id_of, parse_time, text_of
from .signatures import sign_request

log = logging.getLogger("fedibooru.remote")

MAX_RESPONSE = 3_000_000
MAX_THUMB = 1_000_000
MAX_WAIT = 60                       # seconds
MAX_TAGS = 1000
ACTOR_REFRESH = timedelta(days=1)
REFRESH = timedelta(minutes=10)              # for boorus nobody here follows
FOLLOWED_REFRESH = timedelta(days=1)         # those we follow tell us about changes
USER_TYPES = {"Person", "Service", "Application", "Organization"}
EXTENSIONS = {media: ext for media, ext in files.ALL_TYPES.values()}


class FetchError(Exception):
    """`gone`: the server answered that it has no such thing."""

    def __init__(self, message: str, gone: bool = False):
        super().__init__(message)
        self.gone = gone


def _retried(work):
    """Two people may open the same new thing at once. Whoever stores it second looks again."""
    @functools.wraps(work)
    def wrapper(db: Session, *args, **kwargs):
        for _ in range(4):
            try:
                return work(db, *args, **kwargs)
            except IntegrityError:
                db.rollback()
        raise FetchError("too many people are opening this at once")
    return wrapper


# ---- safety ----------------------------------------------------------------------------------


def server_level(db: Session, url_or_domain: str) -> str | None:
    """"block", "limit", or None for a server that's neither. A rule for a server covers its subdomains too."""
    host = url_or_domain if "://" not in url_or_domain else urls.host_of(url_or_domain)
    host = host.lower().split(":")[0]
    levels = {level for d, level in db.execute(select(BlockedServer.domain, BlockedServer.level))
              if host == d or host.endswith("." + d)}
    return "block" if "block" in levels else "limit" if levels else None


def is_blocked(db: Session, url_or_domain: str) -> bool:
    return server_level(db, url_or_domain) == "block"


def is_limited(db: Session, url_or_domain: str) -> bool:
    """Everything from a limited server waits for a moderator, and its boorus aren't listed here."""
    return server_level(db, url_or_domain) == "limit"


def _check_url(request: httpx.Request) -> None:
    """Refuse addresses inside our own network. Runs for every request, redirects included."""
    parts = urlsplit(str(request.url))
    if settings.allow_private:
        return
    if parts.scheme != "https":
        raise FetchError(f"refusing an address that isn't https: {request.url}")
    try:
        infos = socket.getaddrinfo(parts.hostname or "", parts.port or 443, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError) as e:
        raise httpx.ConnectError(f"can't find {parts.hostname}: {e}") from None
    if any(not ipaddress.ip_address(info[4][0].split("%")[0]).is_global for info in infos):
        raise FetchError(f"refusing to connect to a private address ({parts.hostname})")


_client: httpx.Client | None = None
_client_lock = threading.Lock()


def client() -> httpx.Client:
    global _client
    with _client_lock:
        if _client is None:
            from .. import __version__
            _client = httpx.Client(timeout=httpx.Timeout(10.0, connect=5.0), follow_redirects=True, max_redirects=3,
                                   headers={"User-Agent": f"fedibooru/{__version__} (+{settings.base_url})"},
                                   event_hooks={"request": [_check_url]})
        return _client


# Servers that just couldn't be reached, and until when not to make another reader wait for them.
_down: dict[str, float] = {}


def reachable(domain: str) -> bool:
    return _down.get(domain, 0) < time.monotonic()


def heard_from(url: str) -> None:
    _down.pop(urls.host_of(url), None)


def _get(url: str, headers: dict, params: dict | None = None, limit: int = MAX_RESPONSE) -> tuple[httpx.Response, bytes]:
    """GET, reading no more than `limit` bytes, for no longer than MAX_WAIT."""
    end = time.monotonic() + MAX_WAIT
    try:
        with client().stream("GET", url, headers=headers, params=params) as resp:
            heard_from(url)
            if resp.status_code >= 400:
                raise FetchError(f"{url}: HTTP {resp.status_code}", gone=resp.status_code in (404, 410))
            body = b""
            for chunk in resp.iter_bytes():
                body += chunk
                if len(body) > limit:
                    raise FetchError(f"{url}: the answer is too large")
                if time.monotonic() > end:
                    raise FetchError(f"{urls.host_of(url)} is too slow")
            return resp, body
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        log.info("couldn't get %s: %s: %s", url, type(e).__name__, e)
        _down[urls.host_of(url)] = time.monotonic() + 60
        raise FetchError(f"{urls.host_of(url)} couldn't be reached") from None


def _json(url: str, body: bytes) -> dict:
    try:
        data = json.loads(body)
    except ValueError:
        raise FetchError(f"{url}: not JSON") from None
    if not isinstance(data, dict):
        raise FetchError(f"{url}: not an object")
    return data


def fetch(db: Session, url: str) -> dict:
    """Get an ActivityPub object. Ends the caller's transaction, so nothing's locked while we wait."""
    if urls.is_local(url):
        raise FetchError(f"{url} is on this server")
    if is_blocked(db, url):
        raise FetchError(f"{urls.host_of(url)} is blocked here")
    private, _ = instance_keys(db)
    db.commit()
    headers = sign_request("GET", url, f"{urls.instance_actor()}#main-key", private, extra_headers={"Accept": ACCEPT})
    resp, body = _get(url, headers)
    data = _json(url, body)
    if data.get("id") is not None and (not isinstance(data["id"], str)
                                       or urls.host_of(data["id"]) != urls.host_of(str(resp.url))):
        raise FetchError(f"{url}: its id is on another server")
    return data


def webfinger(db: Session, name: str, domain: str) -> str:
    """The id of name@domain."""
    if is_blocked(db, domain):
        raise FetchError(f"{domain} is blocked here")
    db.commit()
    error = FetchError(f"can't find {name}@{domain}")
    # In testing, http goes first: a failed https attempt would mark the server as down for everyone.
    for scheme in ("http", "https") if settings.allow_private else ("https",):
        url = f"{scheme}://{domain}/.well-known/webfinger"
        try:
            _, body = _get(url, {"Accept": "application/jrd+json, application/json"},
                           {"resource": f"acct:{name}@{domain}"})
            for link in as_list(_json(url, body).get("links")):
                if isinstance(link, dict) and link.get("rel") == "self" and "json" in text_of(link.get("type")) \
                        and isinstance(link.get("href"), str):
                    return link["href"]
        except FetchError as e:
            error = e
    raise error


# ---- people and boorus ---------------------------------------------------------------------------


def _pem(data: dict) -> str | None:
    key = data.get("publicKey")
    key = key[0] if isinstance(key, list) and key else key
    pem = key.get("publicKeyPem") if isinstance(key, dict) else None
    return pem if isinstance(pem, str) else None


def _shared_inbox(data: dict) -> str | None:
    endpoints = data.get("endpoints")
    return _same_host(data, endpoints.get("sharedInbox")) if isinstance(endpoints, dict) else None


def _same_host(data: dict, value) -> str | None:
    """An address of the object's, if it's on the object's own server."""
    value = id_of(value)
    return value if value and urls.host_of(value) == urls.host_of(data["id"]) else None


def _web_url(data: dict, value) -> str | None:
    for v in as_list(value):
        v = v.get("href") if isinstance(v, dict) else v
        if isinstance(v, str) and v.startswith(("https://", "http://")) and len(v) < 2000:
            return v
    return data["id"]


def store_actor(db: Session, data: dict) -> User | Booru:
    ap_id = data.get("id")
    if not isinstance(ap_id, str) or urls.is_local(ap_id) or not ap_id.startswith(("https://", "http://")):
        raise FetchError("not a usable actor")
    domain = urls.host_of(ap_id)
    name = clean_line(text_of(data.get("preferredUsername")) or ap_id.rstrip("/").rsplit("/", 1)[-1], 64)

    if data.get("type") == "Group":
        if not isinstance(data.get("booruProtocol"), int):
            raise FetchError(f"!{name}@{domain} is a group on other software, not a booru")
        name = name.lower()
        if not valid_name(name) or not DOMAIN_RE.fullmatch(domain) or not _same_host(data, data.get("inbox")):
            raise FetchError(f"!{name}@{domain} isn't a booru this server can use")
        booru = db.scalar(select(Booru).where(Booru.ap_id == ap_id))
        if booru is None:
            if db.scalar(select(Booru.id).where(Booru.name == name, Booru.domain == domain)):
                raise FetchError(f"!{name}@{domain} isn't at the address it used to have")
            booru = Booru(ap_id=ap_id, name=name, domain=domain, local=False)
            db.add(booru)

        def choice(key: str, allowed, default: str) -> str:
            value = data.get(key)
            return value if isinstance(value, str) and value in allowed else default
        booru.title = clean_line(text_of(data.get("name")), 100) or name
        booru.description = clean_text(text_of(data.get("description")), 500)
        booru.rules = clean_text(text_of(data.get("rules")), 5000)
        booru.accent = choice("accent", boorus.ACCENTS, "")
        booru.max_rating = choice("maxRating", RATINGS, "explicit")
        booru.upload_policy = choice("uploadPolicy", boorus.UPLOAD_POLICIES, "review")
        booru.comment_policy = choice("commentPolicy", boorus.COMMENT_POLICIES, "anyone")
        booru.remote_votes = data.get("remoteVotes") is not False
        most, icon = data.get("maxFileBytes"), data.get("icon")
        booru.max_file_bytes = most if type(most) is int and 0 < most < 10**12 else None
        booru.logo = _same_host(data, icon.get("url")) if isinstance(icon, dict) else None
        booru.url, booru.inbox, booru.shared_inbox = _web_url(data, data.get("url")), data["inbox"], _shared_inbox(data)
        booru.followers_url, booru.posts_url = id_of(data.get("followers")), _same_host(data, data.get("posts"))
        booru.public_key_pem, booru.fetched_at, booru.deleted = _pem(data), utcnow(), False
        db.flush()
        return booru

    if data.get("type") in USER_TYPES:
        user = db.scalar(select(User).where(User.ap_id == ap_id))
        if user is None:
            clash = db.scalar(select(User).where(User.username == name, User.domain == domain))
            if clash is not None:              # an older account of that name, with another id
                clash.username = f"{clash.username}~{clash.id}"[:80]
                db.flush()
            user = User(ap_id=ap_id, username=name, domain=domain, local=False)
            db.add(user)
        user.username = name
        user.display_name = clean_line(text_of(data.get("name")), 80) or None
        user.bio = from_html(text_of(data.get("summary")), 500)
        user.avatar, user.banner = _picture_url(data.get("icon")), _picture_url(data.get("image"))
        user.links = json.dumps([[clean_line(text_of(a.get("name")), 30), clean_line(from_html(text_of(a.get("value")), 200), 200)]
                                 for a in as_list(data.get("attachment")) if isinstance(a, dict) and a.get("type") == "PropertyValue"
                                 and text_of(a.get("name")) and text_of(a.get("value"))][:4], ensure_ascii=False)
        user.url, user.inbox = _web_url(data, data.get("url")), _same_host(data, data.get("inbox"))
        user.shared_inbox, user.public_key_pem = _shared_inbox(data), _pem(data)
        user.is_bot, user.fetched_at = data["type"] != "Person", utcnow()
        db.flush()
        return user
    raise FetchError(f"{ap_id} is neither a person nor a booru")


def _picture_url(value) -> str | None:
    """The address of an actor's icon or image. Shown from where it is, like a remote booru's logo."""
    if isinstance(value, list):
        value = value[0] if value else None
    url = text_of(value.get("url")) if isinstance(value, dict) else text_of(value)
    url = url if isinstance(url, str) else ""
    scheme = "https?" if settings.allow_private else "https"       # plain http only between test servers
    return url[:1000] if re.fullmatch(scheme + r"://[^\s\"'<>]+", url or "") else None


def find_actor(db: Session, ap_id: str) -> User | Booru | None:
    return (db.scalar(select(User).where(User.ap_id == ap_id))
            or db.scalar(select(Booru).where(Booru.ap_id == ap_id)))


def get_actor(db: Session, ap_id: str, refresh: bool = False) -> User | Booru:
    actor = find_actor(db, ap_id)
    if actor is not None and (actor.local or (isinstance(actor, User) and actor.deleted)):
        return actor
    if actor is not None and not refresh and actor.fetched_at and utcnow() - actor.fetched_at < ACTOR_REFRESH:
        return actor
    try:
        return store_actor(db, fetch(db, ap_id))
    except FetchError as e:
        if actor is not None and not refresh and not e.gone:
            return actor                  # their server may just be down
        raise


def user_or_stub(db: Session, ap_id: str) -> User:
    """Someone credited with a post, even if their server can't be asked about them."""
    user = db.scalar(select(User).where(User.ap_id == ap_id))
    if user is not None:
        return user
    domain = urls.host_of(ap_id)
    name = clean_line(ap_id.rstrip("/").rsplit("/", 1)[-1], 64) or "unknown"
    if db.scalar(select(User.id).where(User.username == name, User.domain == domain)):
        name = f"{name[:50]}~{hashlib.sha256(ap_id.encode()).hexdigest()[:8]}"
    user = User(ap_id=ap_id, username=name, domain=domain, local=False, url=ap_id)
    db.add(user)
    db.flush()
    return user


@_retried
def get_booru(db: Session, name: str, domain: str) -> Booru:
    """The booru !name@domain, asking its server if we don't know it or may be out of date."""
    booru = db.scalar(select(Booru).where(Booru.name == name, Booru.domain == domain))
    if domain == settings.domain:
        if booru is None:
            raise FetchError(f"There's no booru called !{name} here.", gone=True)
        return booru
    if not DOMAIN_RE.fullmatch(domain) or not valid_name(name):
        raise FetchError("An address looks like !name@example.com.", gone=True)
    if is_blocked(db, domain):
        raise FetchError(f"{domain} is blocked here.")
    actor = get_actor(db, booru.ap_id if booru else webfinger(db, name, domain))
    if not isinstance(actor, Booru):
        raise FetchError(f"{name}@{domain} is a person, not a booru.", gone=True)
    db.commit()
    return actor


# ---- posts ----------------------------------------------------------------------------------------------


def _number(value, most: int = 10**12) -> int:
    return value if type(value) is int and 0 <= value <= most else 0


def tag_names(value) -> dict[str, str | None]:
    """Tags in a message, cleaned as if someone here had typed them."""
    found: dict[str, str | None] = {}
    for item in as_list(value)[:MAX_TAGS]:
        item = {"name": item} if isinstance(item, str) else item
        if isinstance(item, dict) and (name := tags.clean_name(text_of(item.get("name")))):
            kind = item.get("tagType")
            found[name] = kind if isinstance(kind, str) and kind in tags.TYPES else None
    return found


def store_post(db: Session, booru: Booru, data: dict) -> Post | None:
    """Keep a copy of a post that its booru's server described. None if this server doesn't want it."""
    ap_id, number, sha256, rating = data.get("id"), data.get("number"), text_of(data.get("sha256")), data.get("rating")
    attachment = next((a for a in as_list(data.get("attachment")) if isinstance(a, dict)), {})
    file_url, media_type = _same_host(data, attachment.get("url")) if isinstance(ap_id, str) else None, attachment.get("mediaType")
    if (not isinstance(ap_id, str) or booru.local or urls.host_of(ap_id) != urls.host_of(booru.ap_id)
            or id_of(data.get("audience")) != booru.ap_id or type(number) is not int or not 0 < number < 2**53
            or rating not in RATINGS or not re.fullmatch(r"[0-9a-f]{64}", sha256) or file_url is None
            or media_type not in EXTENSIONS):
        raise FetchError("that isn't a post this server can use")
    post = db.scalar(select(Post).where(Post.ap_id == ap_id))
    if post is not None and (post.booru_id != booru.id or (post.status == "removed" and post.reason == "admin")):
        return None
    names = tag_names(data.get("booruTags"))
    unwanted = (RATINGS.index(rating) > RATINGS.index(settings.max_rating) or posts.is_banned(db, sha256)
                or tags.forbidden().intersection(names))
    if unwanted:
        if post is not None and post.status == "live":
            posts.drop(db, post, "")
        return None
    new = post is None
    if new:
        clash = posts.get(db, booru, number)
        if clash is not None:
            raise FetchError("another post has that number")
        when = min(parse_time(data.get("published")) or utcnow(), utcnow())
        post = Post(booru_id=booru.id, number=number, ap_id=ap_id, published_at=when, sort=posts.sort_key(when), score=0)
        post.booru = booru
    elif post.sha256 != sha256:
        files.thumb_path(post.thumb_key).unlink(missing_ok=True)
    was_live = not new and post.status == "live"
    post.status, post.reason, post.sha256, post.rating = "live", "", sha256, rating
    post.media_type, post.ext = media_type, EXTENSIONS[media_type]
    post.file_url, post.thumb_url = file_url, _same_host(data, data.get("thumbnail"))
    post.size, post.width, post.height = (_number(data.get("fileSize")), _number(attachment.get("width"), 10**6),
                                          _number(attachment.get("height"), 10**6))
    post.source, post.description = clean_url(text_of(data.get("sourceUrl"))), clean_text(text_of(data.get("description")), 5000)
    post.tags_locked, post.fav_count = data.get("tagsLocked") is True, _number(data.get("favourites"))
    post.score = _number(data["score"]) if "score" in data else post.fav_count       # older servers counted favourites
    post.up_votes, post.down_votes = _number(data.get("upVotes")), _number(data.get("downVotes"))
    uploader = id_of(data.get("uploader"))
    known = uploader and uploader.startswith(("https://", "http://")) and len(uploader) < 1000
    post.uploader_id = user_or_stub(db, uploader).id if known and (not urls.is_local(uploader) or find_actor(db, uploader)) else None
    post.updated_at, post.fetched_at = parse_time(data.get("updated")) or post.published_at, utcnow()
    db.add(post)                           # only now: looking people up would have saved it half finished
    db.flush()
    if not new and not was_live:
        tags.count(db, post, 1)
    if not new and isinstance(data.get("commentVotes"), list):     # its home has the last word, as on the post's own votes
        votes = {id_of(v): v for v in data["commentVotes"][:1000] if isinstance(v, dict)}
        for comment in db.scalars(select(Comment).where(Comment.post_id == post.id, Comment.status == "shown")):
            v = votes.get(comment.ap_id, {})
            comment.up_votes, comment.down_votes = _number(v.get("upVotes")), _number(v.get("downVotes"))
    has = {t.name: t.type for t in tags.of(db, post)}
    tags.take(db, post, [n for n in has if n not in names])
    tags.put(db, post, {n: t or "general" for n, t in names.items() if has.get(n) != (t or "general")}, retype=True)
    return post


@_retried
def fetch_post(db: Session, booru: Booru, number: int) -> Post | None:
    """Get or refresh one post."""
    known = posts.get(db, booru, number)
    ap_id = known.ap_id if known else f"{booru.ap_id}/{number}"
    try:
        data = fetch(db, ap_id)
        if data.get("type") == "Tombstone":
            raise FetchError("it has been removed", gone=True)
        post = store_post(db, booru, data)
        db.commit()
        posts.clean_files(db)
        return post
    except FetchError as e:
        if e.gone and known is not None and known.status == "live":
            posts.drop(db, known, "")
            db.commit()
            posts.clean_files(db)
        raise


def has_followers(db: Session, booru: Booru) -> bool:
    return db.scalar(select(Follow.id).join(User, Follow.user_id == User.id).where(
        Follow.booru_id == booru.id, Follow.accepted, User.local).limit(1)) is not None


def is_stale(db: Session, booru: Booru, when) -> bool:
    """Whether something copied then should be looked at again. Boorus that people here follow tell us about changes."""
    return when is None or utcnow() - when > (FOLLOWED_REFRESH if has_followers(db, booru) else REFRESH)


@_retried
def copy_page(db: Session, booru: Booru, page: int) -> bool:
    """Copy a page of a booru's posts, newest first. Says whether there are more."""
    if not booru.posts_url:
        return False
    data = fetch(db, f"{booru.posts_url}?page={page}")
    for item in as_list(data.get("orderedItems"))[:200]:
        if isinstance(item, dict):
            try:
                store_post(db, booru, item)
            except FetchError as e:
                log.info("couldn't use a post from %s: %s", booru.address, e)
    if page == 1:
        booru.synced_at, booru.post_count = utcnow(), _number(data.get("totalItems"))
    db.commit()
    posts.clean_files(db)
    return bool(data.get("next"))


def fetch_picture(db: Session, url: str, limit: int) -> bytes:
    """A picture from another server, read only as far as `limit`."""
    if is_blocked(db, url):
        raise FetchError(f"{urls.host_of(url)} is blocked here")
    db.commit()
    return _get(url, {"Accept": "image/*"}, limit=limit)[1]


def fetch_thumb(db: Session, post: Post) -> bool:
    """Keep a copy of a post's thumbnail."""
    if not post.thumb_url or not reachable(urls.host_of(post.thumb_url)):
        return False
    key = post.thumb_key
    try:
        files.save_thumb(key, fetch_picture(db, post.thumb_url, MAX_THUMB))
        return True
    except (FetchError, ServiceError) as e:
        log.info("couldn't get a thumbnail: %s", e)
        return False


# ---- comments -----------------------------------------------------------------------------------------------


def comment_text(data: dict) -> str:
    source = data.get("source")
    if data.get("booruComment") is True and isinstance(source, dict) and source.get("mediaType") == "text/plain":
        return clean_text(text_of(source.get("content")), 5000)
    text = from_html(text_of(data.get("content")), 5000)
    return re.sub(r"^(\s*@[\w.-]+(@[\w.:-]+)?\s+)+", "", text).strip() or text      # who it's to, which other software puts first


def store_comment(db: Session, post: Post, data: dict, author: User, status: str) -> Comment | None:
    ap_id, text = data.get("id"), comment_text(data)
    if not isinstance(ap_id, str) or id_of(data.get("attributedTo")) != author.ap_id \
            or urls.host_of(ap_id) != urls.host_of(author.ap_id) or not text:
        raise FetchError("that isn't a comment this server can use")
    reply_to = id_of(data.get("inReplyTo"))
    comment = Comment(ap_id=ap_id, post_id=post.id, author_id=author.id, text=text, status=status,
                      reply_to=reply_to if reply_to != post.ap_id else None,
                      published_at=min(parse_time(data.get("published")) or utcnow(), utcnow()))
    comment.post, comment.author = post, author
    db.add(comment)
    db.flush()
    return comment
