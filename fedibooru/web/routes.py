"""The pages people browse: boorus, posts, tags and people."""

from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import aliases, boorus, comments, feeds, files, flags, pools, posts, stats, tagwiki, ratelimit, reports, search, suggestions, tags, urls
from ..accounts import find_handle
from ..ap import remote, serialize, wants_activitypub
from ..ap.remote import FetchError
from ..ap.routes import ap, comment_response, tombstone
from ..config import settings
from ..db import get_db
from ..errors import ServiceError
from ..models import Booru, Comment, LogEntry, Post, Proposal, Tag, TagAlias, TagChange, User
from .deps import FORM, address, current_user, flash, link_to, many, render, require_user, safe_path

log = logging.getLogger("fedibooru")
router = APIRouter()
FOREVER = {"Cache-Control": "public, max-age=31536000, immutable"}


def go(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


def _may_fetch(request: Request, user: User | None) -> None:
    """Opening things this server doesn't have yet makes it ask others, so that has a limit."""
    limiter, key = (ratelimit.fetches_member, (user.id,)) if user else (ratelimit.fetches_guest, (address(request),))
    if not limiter.allow(key):
        raise ServiceError("You've opened many things from other servers in a short time. Try again later" +
                           ("." if user else ", or log in."), 429)


def booru_at(request: Request, db: Session, user: User | None, handle: str) -> Booru:
    name, _, domain = handle.strip().lower().lstrip("!").partition("@")
    domain = domain or settings.domain
    booru = boorus.find(db, f"{name}@{domain}")
    if domain == settings.domain:
        if booru is None:
            raise ServiceError(f"There's no booru called !{name} here.", 404)
        if booru.deleted:
            raise ServiceError("This booru has been deleted.", 410)
        return booru
    if remote.is_blocked(db, domain):
        raise ServiceError(f"This server has blocked {domain}.", 403)
    if booru is None or booru.deleted or remote.is_stale(db, booru, booru.synced_at):
        _may_fetch(request, user)
        try:
            booru = remote.get_booru(db, name, domain)
            if remote.reachable(domain) and remote.is_stale(db, booru, booru.synced_at):
                remote.copy_page(db, booru, 1)
        except FetchError as e:
            db.rollback()
            booru = boorus.find(db, f"{name}@{domain}")
            if booru is None or booru.deleted:
                raise ServiceError(f"Couldn't open !{name}@{domain}. {e}", 404) from None
            log.info("showing a copy of %s: %s", booru.address, e)
    return booru


def post_at(request: Request, db: Session, user: User | None, handle: str, number: int, fresh: bool = False) -> Post:
    booru = booru_at(request, db, user, handle)
    post = posts.get(db, booru, number)
    if not booru.local and remote.reachable(booru.domain) and (
            post is None or (fresh and post.status == "live" and remote.is_stale(db, booru, post.fetched_at))):
        _may_fetch(request, user)
        try:
            post = remote.fetch_post(db, booru, number)
        except FetchError as e:
            db.rollback()
            log.info("couldn't fetch %s/%s: %s", booru.address, number, e)
            post = posts.get(db, booru, number)
    if post is None:
        raise ServiceError("There's no such post, or this server doesn't show it.", 404)
    if post.status == "removed":
        raise ServiceError("This post has been removed." + (f" {post.reason}" if post.reason not in ("", "admin") else ""), 410)
    if not posts.can_see(db, user, post):
        raise ServiceError("This post is waiting for a moderator.", 404)
    return post


# ---- pictures --------------------------------------------------------------------------------------------


def _file(path: Path, media_type: str, public: bool) -> FileResponse:
    if not path.is_file():
        raise HTTPException(404, "There's no such picture.")
    return FileResponse(path, media_type=media_type, headers=FOREVER if public else {"Cache-Control": "private, no-store"})


@router.get("/file/{sha256}.{ext}")
def picture(sha256: str, ext: str, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    """A picture posted here. Other servers link to it too."""
    found = db.scalars(select(Post).join(Booru, Post.booru_id == Booru.id).where(
        Post.sha256 == sha256, Post.ext == ext, Booru.local, Post.status != "removed")).all()
    public = any(p.status == "live" for p in found)
    if not public and not any(posts.can_see(db, user, p) for p in found):
        raise HTTPException(404, "There's no such picture.")
    return _file(files.path(sha256, ext), files.MEDIA_TYPES[ext], public)


@router.get("/thumb/{post_id}")
def thumb(post_id: int, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    post = db.get(Post, post_id)
    if post is None or not posts.can_see(db, user, post):
        raise HTTPException(404, "There's no such picture.")
    path = files.thumb_path(post.thumb_key)
    if not post.booru.local and not path.is_file() and not remote.fetch_thumb(db, post):
        raise HTTPException(404, "Its server couldn't be reached.")
    response = _file(path, "image/webp", post.status == "live")
    if not post.booru.local:
        response.headers["Cache-Control"] = "public, max-age=3600"      # its picture may be replaced
    return response


@router.get("/counter/{name}")
def digit(name: str):
    """A picture of a digit, for a booru's post counter."""
    stem, _, ext = name.partition(".")
    if len(stem) != 32 or not all(c in "0123456789abcdef" for c in stem) or ext not in files.MEDIA_TYPES:
        raise HTTPException(404, "There's no such picture.")
    return _file(files.digit_path(name), files.MEDIA_TYPES[ext], True)


@router.get("/logo/{name}")
def logo(name: str, db: Session = Depends(get_db)):
    if (db.scalar(select(Booru.id).where(Booru.local, Booru.logo == name)) is None
            and db.scalar(select(User.id).where(User.local, (User.avatar == name) | (User.banner == name)).limit(1)) is None):
        raise HTTPException(404, "There's no such picture.")
    return _file(files.logo_path(name), "image/webp", True)


# ---- the front page and searching everything ---------------------------------------------------------------


@router.get("/")
def front(request: Request, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    followed = boorus.followed(db, user)
    found, _ = search.find(db, "in:following" if followed else "", None, user, size=18)
    return render(request, "front.html", user, here_boorus=boorus.directory(db, True)[:12], followed=followed, posts=found)


@router.get("/posts")
def all_posts(request: Request, q: str = "", page: int = 1, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    if q.strip().startswith("!") and "@" in q:
        return go(f"/b/{q.strip().lstrip('!')}")
    page = min(max(page, 1), 1000)
    found, total = search.find(db, q, None, user, page)
    return render(request, "posts.html", user, booru=None, posts=found, total=total, page=page, q=q, size=settings.posts_per_page, side=search.tags_among(db, found))


@router.get("/random")
def random_post(q: str = "", user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    return _random(db, None, q, user)


@router.get("/feed.atom")
def site_feed(q: str = "", db: Session = Depends(get_db)):
    return Response(feeds.atom(db, None, q[:500]), media_type="application/atom+xml")


def _random(db: Session, booru: Booru | None, q: str, user: User | None):
    """One post among those found, at random."""
    query = search.parse(q)
    query.order = "random"
    ids = search.build(db, query, booru, user)
    post_id = db.scalar(ids.limit(1)) if ids is not None else None
    if post_id is None:
        raise ServiceError("Nothing has all of that.", 404)
    post = db.get(Post, post_id)
    return go(link_to(post.path, q=q))


@router.get("/boorus")
def directory(request: Request, address: str = "", user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    if address.strip():
        return go(f"/b/{address.strip().lstrip('!')}")
    return render(request, "boorus.html", user, here_boorus=boorus.directory(db, True), elsewhere=boorus.directory(db, False))


@router.get("/about")
def about(request: Request, user: User | None = Depends(current_user)):
    return render(request, "about.html", user)


@router.get("/help")
def help_page(request: Request, user: User | None = Depends(current_user)):
    return render(request, "help.html", user)


@router.get("/api/tags")
def suggest(q: str = "", booru: str = "", db: Session = Depends(get_db)):
    where = boorus.find(db, booru) if booru else None
    return JSONResponse(tags.suggest(db, where, q[:100]))


@router.get("/api/kinds")
def kinds(names: str = "", booru: str = "", db: Session = Depends(get_db)):
    """What each of these tags is in a booru, for the chips under a tag box: its kind and how often it's used, or the
    name it stands for. A tag that isn't there yet is left out, and shown as new."""
    where = boorus.find(db, booru) if booru else None
    wanted = {tags.clean_name(n) for n in names.split()[:100]} - {""}
    if where is None or not wanted:
        return JSONResponse({})
    found = {t.name: {"type": t.type, "count": t.count} for t in db.scalars(
        select(Tag).where(Tag.booru_id == where.id, Tag.name.in_(wanted), Tag.count > 0))}
    for old, new in db.execute(select(TagAlias.old_name, TagAlias.new_name).where(TagAlias.booru_id == where.id, TagAlias.old_name.in_(wanted))):
        found[old] = {"alias": new}
    return JSONResponse(found)


@router.get("/api/seen")
def seen(sha256: str = "", booru: str = "", user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    """Whether a file is in this booru already, asked before it's sent. It says no more than the upload itself would:
    a live post's number, or that it waits, to the one who sent it or a moderator."""
    where = boorus.find(db, booru) if booru else None
    if user is None or where is None or not where.local or len(sha256) != 64:
        return JSONResponse({})
    same = db.scalar(select(Post).where(Post.booru_id == where.id, Post.sha256 == sha256.lower(), Post.status.in_(("live", "held"))))
    if same is None:
        return JSONResponse({})
    if same.status == "live":
        return JSONResponse({"number": same.number, "path": same.path})
    if same.uploader_id == user.id or boorus.moderates(db, user, where):
        return JSONResponse({"held": True})
    return JSONResponse({})


# ---- people ----------------------------------------------------------------------------------------------


@router.get("/u/{handle}")
def person(request: Request, handle: str, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    who = find_handle(db, handle)
    if wants_activitypub(request.headers.get("accept")):
        if who is None or not who.local:
            raise HTTPException(404, "Nobody here by that name")
        return tombstone(who.ap_id) if who.deleted else ap(serialize.user_actor(who))
    if who is None or who.deleted:
        raise ServiceError("This server doesn't know anyone by that name.", 404)
    from .. import artists, messages, profiles
    uploads, total = search.find(db, f"user:{who.username}@{who.domain}", None, user, size=24)
    favourites, likes = search.find(db, f"fav:{who.username}@{who.domain}", None, user, size=12) if who.show_favourites else ([], 0)
    return render(request, "person.html", user, who=who, uploads=uploads, total=total, favourites=favourites, likes=likes,
                  showcase=profiles.showcased(db, who, search.seen_by(user)),
                  may_message=user is not None and messages.may_send(db, user, who, quiet=True),
                  page_accent=who.page_accent if who.local else "", artist_pages=artists.of_user(db, who))


# ---- starting a booru --------------------------------------------------------------------------------------


@router.get("/new-booru")
def new_booru_page(request: Request, user: User = Depends(require_user)):
    return render(request, "new_booru.html", user)


@router.post("/new-booru", dependencies=FORM)
def new_booru(request: Request, name: str = Form(""), title: str = Form(""), description: str = Form(""),
              upload_policy: str = Form("review"), max_rating: str = Form("safe"), user: User = Depends(require_user),
              db: Session = Depends(get_db)):
    try:
        booru = boorus.create(db, user, name, title, description, upload_policy, max_rating)
    except ServiceError as e:
        db.rollback()
        return render(request, "new_booru.html", user, status=e.status, problem=e.message, form=dict(
            name=name, title=title, description=description, upload_policy=upload_policy, max_rating=max_rating))
    flash(request, f"{booru.title} is ready. Add the first picture!")
    return go(f"{booru.path}/upload")


# ---- a booru ------------------------------------------------------------------------------------------------


@router.get("/b/{handle}")
def booru_page(request: Request, handle: str, q: str | None = None, page: int | None = None,
               user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    """The front page: the booru's name, a search box and the post counter. Old links with a search still work."""
    if wants_activitypub(request.headers.get("accept")):
        booru = db.scalar(select(Booru).where(Booru.local, Booru.name == handle.lower()))
        if booru is None:
            raise HTTPException(404, "There's no such booru here")
        return tombstone(booru.ap_id) if booru.deleted else ap(serialize.booru_actor(booru))
    if q is not None or page is not None:
        return catalog(request, handle, q or "", page or 1, user, db)
    booru = booru_at(request, db, user, handle)
    return render(request, "booru_front.html", user, booru=booru, digits=boorus.digits(db, booru))


@router.get("/b/{handle}/posts")
def catalog(request: Request, handle: str, q: str = "", page: int = 1, user: User | None = Depends(current_user),
            db: Session = Depends(get_db)):
    booru = booru_at(request, db, user, handle)
    page = min(max(page, 1), 100_000)
    found, total = search.find(db, q, booru, user, page)
    wiki = wiki_name = None
    words = q.split()
    if booru.local and len(words) == 1 and not any(c in words[0] for c in ":*-~"):   # one tag: what it's about
        wiki_name = tagwiki.name_of(db, booru, words[0])
        wiki = tagwiki.page(db, booru, wiki_name)
    return render(request, "posts.html", user, booru=booru, posts=found, total=total, page=page, q=q, size=booru.page_size,
                  side=search.tags_among(db, found), follow=boorus.following(db, user, booru),
                  moderates=boorus.moderates(db, user, booru), bulk=posts.may_bulk(db, user, booru),
                  wiki=wiki if wiki and wiki.text else None, wiki_name=wiki_name)


@router.get("/b/{handle}/posts/{numbers}")
def chosen_posts(request: Request, handle: str, numbers: str, page: int = 1, user: User | None = Depends(current_user),
                 db: Session = Depends(get_db)):
    """Posts by number, as in /posts/8-10 or /posts/8,9,12: where uploading several leads."""
    from .. import alike
    booru, page = booru_at(request, db, user, handle), min(max(page, 1), 100_000)
    if (result := search.by_number(db, numbers, booru, user, page)) is None:
        raise ServiceError("There's no such page.", 404)
    found, total = result
    mine = [p for p in found if user and p.uploader_id == user.id][:MOST_AT_ONCE]
    like = [(p, other, d) for p in mine for other, d in alike.near(db, p, alike.VERY)[:1]
            if other.status == "live" and other.number < p.number] if booru.local else []
    return render(request, "posts.html", user, booru=booru, posts=found, total=total, page=page, q=f"id:{numbers}", size=booru.page_size,
                  side=search.tags_among(db, found), follow=boorus.following(db, user, booru),
                  moderates=boorus.moderates(db, user, booru), bulk=posts.may_bulk(db, user, booru),
                  chosen=f"{booru.catalog}/{numbers}", held=sum(p.status == "held" for p in found), like=like, alike_words=alike.words)


@router.get("/b/{handle}/random")
def booru_random(request: Request, handle: str, q: str = "", user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    return _random(db, booru_at(request, db, user, handle), q, user)


@router.get("/b/{handle}/feed.atom")
def booru_feed(request: Request, handle: str, q: str = "", db: Session = Depends(get_db)):
    return Response(feeds.atom(db, booru_at(request, db, None, handle), q[:500]), media_type="application/atom+xml")


@router.get("/b/{handle}/stats")
def booru_stats(request: Request, handle: str, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    booru = booru_at(request, db, user, handle)
    return render(request, "stats.html", user, booru=booru, s=stats.of(db, booru))


@router.get("/stats")
def site_stats(request: Request, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    found = stats.of(db, None)
    n_boorus = db.scalar(select(func.count()).select_from(Booru).where(Booru.local, Booru.deleted.is_(False))) or 0
    return render(request, "stats.html", user, booru=None, s=found, n_boorus=n_boorus)


@router.get("/b/{handle}/wiki/{name}")
def wiki_page(request: Request, handle: str, name: str, edit: bool = False, user: User | None = Depends(current_user),
              db: Session = Depends(get_db)):
    booru = booru_at(request, db, user, handle)
    tag = tagwiki.name_of(db, booru, name)
    if tag != name:
        return go(f"{booru.path}/wiki/{quote(tag)}" + ("?edit=true" if edit else ""))
    may_edit = False
    if user is not None and booru.local:
        try:
            boorus.may_upload(db, user, booru)
            may_edit = True
        except ServiceError:
            pass
    found = db.scalar(select(Tag).where(Tag.booru_id == booru.id, Tag.name == tag))
    return render(request, "wiki.html", user, booru=booru, tag_name=tag, tag=found, page=tagwiki.page(db, booru, tag),
                  editing=edit and may_edit, may_edit=may_edit, related=tagwiki.related(db, booru, [tag]),
                  aliases=list(db.scalars(select(TagAlias.old_name).where(TagAlias.booru_id == booru.id, TagAlias.new_name == tag))),
                  suggested=suggestions.about(db, booru, tag))


@router.post("/b/{handle}/wiki/{name}", dependencies=FORM)
def wiki_save(request: Request, handle: str, name: str, text: str = Form(""), note: str = Form(""),
              user: User = Depends(require_user), db: Session = Depends(get_db)):
    booru = booru_at(request, db, user, handle)
    tag = tagwiki.name_of(db, booru, name)
    flash(request, "Saved." if tagwiki.write(db, user, booru, tag, text, note) else "Nothing changed.")
    return go(f"{booru.path}/wiki/{quote(tag)}")


@router.get("/b/{handle}/wiki/{name}/history")
def wiki_history(request: Request, handle: str, name: str, version: int = 0, user: User | None = Depends(current_user),
                 db: Session = Depends(get_db)):
    booru = booru_at(request, db, user, handle)
    tag = tagwiki.name_of(db, booru, name)
    versions = tagwiki.history(db, booru, tag)
    shown = next((v for v in versions if v.id == version), None)
    return render(request, "wiki_history.html", user, booru=booru, tag_name=tag, versions=versions, shown=shown)


@router.get("/api/related")
def related_tags(booru: str = "", tags: str = "", db: Session = Depends(get_db)):
    """For the tag box: tags often used with those typed."""
    found = boorus.find(db, booru) if booru else None
    names = [n for n in (t.split(":", 1)[-1] for t in tags.lower().split()[:10]) if n and not n.startswith("-")]
    if found is None or not names:
        return JSONResponse([])
    from .. import tags as tag_rules
    names = [tag_rules.clean_name(n) for n in names]
    return JSONResponse([{"name": n, "type": t, "count": c} for n, t, c in tagwiki.related(db, found, names[-3:], 15)])


@router.get("/b/{handle}/pools")
def pool_list(request: Request, handle: str, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    booru = booru_at(request, db, user, handle)
    return render(request, "pools.html", user, booru=booru, rows=pools.listed(db, booru))


@router.post("/b/{handle}/pools", dependencies=FORM)
def pool_create(request: Request, handle: str, name: str = Form(""), description: str = Form(""), user: User = Depends(require_user),
                db: Session = Depends(get_db)):
    booru = booru_at(request, db, user, handle)
    pool = pools.create(db, user, booru, name, description)
    flash(request, "Made. Add posts from their pages, or type their numbers below.")
    return go(pool.path)


@router.get("/b/{handle}/pools/{pool_id:int}")
def pool_page(request: Request, handle: str, pool_id: int, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    booru = booru_at(request, db, user, handle)
    pool = pools.get(db, booru, pool_id)
    every = pools.posts_in(db, pool)
    seen = search.seen_by(user)
    may_edit = False
    if user is not None and booru.local:
        try:
            boorus.may_upload(db, user, booru)
            may_edit = True
        except ServiceError:
            pass
    return render(request, "pool.html", user, booru=booru, pool=pool, posts=[p for p in every if p.rating in seen],
                  hidden=sum(p.rating not in seen for p in every), order=" ".join(str(p.number) for p in every),
                  may_edit=may_edit)


@router.post("/b/{handle}/pools/{pool_id:int}", dependencies=FORM)
def pool_save(request: Request, handle: str, pool_id: int, name: str = Form(""), description: str = Form(""),
              order: str | None = Form(None), delete: bool = Form(False), user: User = Depends(require_user),
              db: Session = Depends(get_db)):
    booru = booru_at(request, db, user, handle)
    pool = pools.get(db, booru, pool_id)
    if delete:
        pools.delete_pool(db, user, pool)
        flash(request, "The pool is deleted. Its posts are still here.")
        return go(f"{booru.path}/pools")
    left_out = pools.update(db, user, pool, name, description, order)
    flash(request, f"Saved. Not in this booru, so left out: {', '.join(left_out)}." if left_out else "Saved.", "bad" if left_out else "info")
    return go(pool.path)


@router.post("/b/{handle}/{number:int}/pool", dependencies=FORM)
def post_pool(request: Request, handle: str, number: int, pool: int = Form(0), new: str = Form(""), action: str = Form("add"),
              user: User = Depends(require_user), db: Session = Depends(get_db)):
    post = post_at(request, db, user, handle, number)
    if action == "add" and new.strip():
        found = pools.create(db, user, post.booru, new)
    else:
        found = pools.get(db, post.booru, pool)
    if action == "remove":
        pools.take_out(db, user, found, post)
        flash(request, f"Taken out of “{found.name}”.", "done", undo=(f"{post.path}/pool", {"pool": found.id, "action": "add"}))
    elif pools.add(db, user, found, post):
        flash(request, f"Added to “{found.name}”.", "done", undo=(f"{post.path}/pool", {"pool": found.id, "action": "remove"}))
    else:
        flash(request, f"It's in “{found.name}” already.")
    return go(post.path)


@router.post("/b/{handle}/{number:int}/parent", dependencies=FORM)
def post_parent(request: Request, handle: str, number: int, parent: str = Form(""), user: User = Depends(require_user),
                db: Session = Depends(get_db)):
    post = post_at(request, db, user, handle, number)
    wanted = parent.strip().lstrip("#>").strip()
    if wanted and not wanted.isdigit():
        raise ServiceError("Give the parent's post number, such as 123.")
    pools.set_parent(db, user, post, int(wanted) if wanted else None)
    flash(request, "Saved.")
    return go(post.path)


@router.get("/b/{handle}/comments")
def booru_comments(request: Request, handle: str, page: int = 1, user: User | None = Depends(current_user),
                   db: Session = Depends(get_db)):
    booru = booru_at(request, db, user, handle)
    page = min(max(page, 1), 10_000)
    rows, total = comments.recent(db, booru, user, page)
    return render(request, "booru_comments.html", user, booru=booru, rows=rows, total=total, page=page, size=settings.comments_per_page)


@router.post("/b/{handle}/bulk-tags", dependencies=FORM)
def bulk_tags(request: Request, handle: str, changes: str = Form(""), post: list[int] = Form([]), which: str = Form("ticked"),
              q: str = Form(""), page: int = Form(1), user: User = Depends(require_user), db: Session = Depends(get_db)):
    booru = booru_at(request, db, user, handle)
    try:
        changed, same, problems = posts.bulk(db, user, booru, changes, post, q if which == "search" else None)
    except ServiceError as e:
        db.rollback()
        flash(request, e.message, "bad")
        return go(link_to(booru.catalog, q=q, page=page))
    said = [f"Changed {changed} {'post' if changed == 1 else 'posts'}."]
    if same:
        said.append(f"{same} already had {'it' if same == 1 else 'them'} that way.")
    if problems:
        said.append(f"{len(problems)} couldn't be changed: " + "; ".join(problems[:5]) + (" …" if len(problems) > 5 else ""))
    flash(request, " ".join(said), "bad" if problems else "info")
    return go(link_to(booru.catalog, q=q, page=page))


@router.get("/b/{handle}/about")
def booru_about(request: Request, handle: str, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    booru = booru_at(request, db, user, handle)
    rows = db.scalars(select(LogEntry).where(LogEntry.booru_id == booru.id).order_by(LogEntry.id.desc()).limit(50)).all()
    return render(request, "booru_about.html", user, booru=booru, rows=rows, moderates=boorus.moderates(db, user, booru),
                  moderators=[r.user for r in boorus.people(db, booru) if r.role == "moderator"])


@router.get("/b/{handle}/aliases")
def aliases_page(request: Request, handle: str, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    booru = booru_at(request, db, user, handle)
    found_aliases, found_implications = aliases.lists(db, booru)
    return render(request, "aliases.html", user, booru=booru, aliases=found_aliases, implications=found_implications,
                  suggested=suggestions.count(db, [booru.id]), moderates=boorus.moderates(db, user, booru))


@router.post("/b/{handle}/aliases", dependencies=FORM)
def aliases_change(request: Request, handle: str, action: str = Form(""), first: str = Form(""), second: str = Form(""),
                   rule: int = Form(0), user: User = Depends(require_user), db: Session = Depends(get_db)):
    booru = booru_at(request, db, user, handle)
    try:
        if action == "alias":
            moved = aliases.add_alias(db, user, booru, first, second)
            suggestions.made(db, user, booru, "alias", first, second)
            flash(request, f"Saved. {moved} {'post was' if moved == 1 else 'posts were'} changed." if moved else "Saved.")
        elif action == "implication":
            changed = aliases.add_implication(db, user, booru, first, second)
            suggestions.made(db, user, booru, "implication", first, second)
            flash(request, f"Saved. {changed} {'post was' if changed == 1 else 'posts were'} changed." if changed else "Saved.")
        elif action in ("unalias", "unimply"):
            aliases.remove(db, user, booru, "alias" if action == "unalias" else "implication", rule)
            flash(request, "Taken away. Posts keep the tags they have.")
    except ServiceError as e:
        db.rollback()
        flash(request, e.message, "bad")
    return go(f"{booru.path}/aliases#{'implications' if action in ('implication', 'unimply') else 'aliases'}")


SUGGESTION_STATUS = {"approved": "Approved", "declined": "Turned down", "withdrawn": "Taken back"}


def _suggestions_page(request: Request, db: Session, user: User | None, booru: Booru, closed: bool = False, page: int = 1, form: dict | None = None,
                      problem: str = "", status: int = 200):
    if not booru.local:
        raise ServiceError("Suggestions are only for boorus on this server.", 404)
    rows, total = suggestions.listed(db, booru, closed, page)
    return render(request, "suggestions.html", user, status=status, booru=booru, rows=rows, total=total, page=page, size=suggestions.PER_PAGE,
                  closed=closed, votes=suggestions.tallies(db, rows), may_join=suggestions.may_join(db, user, booru), form=form,
                  problem=problem, STATUS=SUGGESTION_STATUS)


@router.get("/b/{handle}/suggestions")
def suggestions_page(request: Request, handle: str, closed: bool = False, page: int = 1, first: str = "",
                     user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    form = {"kind": "alias", "first": first[:200], "second": "", "reason": ""} if first else None
    return _suggestions_page(request, db, user, booru_at(request, db, user, handle), closed, min(max(page, 1), 10_000), form)


@router.post("/b/{handle}/suggestions", dependencies=FORM)
def suggest(request: Request, handle: str, kind: str = Form(""), first: str = Form(""), second: str = Form(""), reason: str = Form(""),
            user: User = Depends(require_user), db: Session = Depends(get_db)):
    booru = booru_at(request, db, user, handle)
    try:
        made = suggestions.add(db, user, booru, kind, first, second, reason)
    except ServiceError as e:
        db.rollback()
        return _suggestions_page(request, db, user, booru, form={"kind": kind, "first": first, "second": second, "reason": reason},
                                 problem=e.message, status=e.status)
    flash(request, "Suggested. You'll be told what the moderators decide.")
    return go(made.path)


@router.get("/b/{handle}/suggestions/{suggestion_id:int}")
def suggestion_page(request: Request, handle: str, suggestion_id: int, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    booru = booru_at(request, db, user, handle)
    row = suggestions.get(db, booru, suggestion_id)
    waits = row.status == "open"
    q = row.first + (f" -{row.second}" if row.kind == "implication" else "")
    return render(request, "suggestion.html", user, booru=booru, s=row, votes=suggestions.tallies(db, [row])[row.id],
                  my_vote=suggestions.vote_of(db, user, row), talk=suggestions.comments_on(db, row), STATUS=SUGGESTION_STATUS,
                  changes=suggestions.would_change(db, row) if waits else 0, examples=search.find(db, q, booru, user, size=6)[0] if waits else [],
                  may_join=suggestions.may_join(db, user, booru), may_discuss=suggestions.may_discuss(db, user, row),
                  moderates=boorus.moderates(db, user, booru))


@router.post("/b/{handle}/suggestions/{suggestion_id:int}/vote", dependencies=FORM)
def vote_on_suggestion(request: Request, handle: str, suggestion_id: int, value: int = Form(0), user: User = Depends(require_user),
                       db: Session = Depends(get_db)):
    row = suggestions.get(db, booru_at(request, db, user, handle), suggestion_id)
    suggestions.vote(db, user, row, value)
    return go(row.path)


@router.post("/b/{handle}/suggestions/{suggestion_id:int}/comment", dependencies=FORM)
def discuss_suggestion(request: Request, handle: str, suggestion_id: int, text: str = Form(""), user: User = Depends(require_user),
                       db: Session = Depends(get_db)):
    row = suggestions.get(db, booru_at(request, db, user, handle), suggestion_id)
    return go(f"{row.path}#c{suggestions.comment(db, user, row, text).id}")


@router.post("/b/{handle}/suggestions/{suggestion_id:int}/comments/{comment_id:int}/remove", dependencies=FORM)
def remove_suggestion_comment(request: Request, handle: str, suggestion_id: int, comment_id: int, user: User = Depends(require_user),
                              db: Session = Depends(get_db)):
    row = suggestions.get(db, booru_at(request, db, user, handle), suggestion_id)
    suggestions.remove_comment(db, user, row, comment_id)
    return go(f"{row.path}#comments")


@router.post("/b/{handle}/suggestions/{suggestion_id:int}/decide", dependencies=FORM)
def decide_suggestion(request: Request, handle: str, suggestion_id: int, action: str = Form(""), note: str = Form(""),
                      user: User = Depends(require_user), db: Session = Depends(get_db)):
    booru = booru_at(request, db, user, handle)
    row = suggestions.get(db, booru, suggestion_id)
    path = row.path
    try:
        if action == "approve":
            changed = suggestions.approve(db, user, row, note)
            flash(request, "Approved." + (f" {changed} {'post was' if changed == 1 else 'posts were'} changed." if changed else ""))
        elif action == "decline":
            suggestions.decline(db, user, row, note)
            flash(request, "Turned down.")
        elif action == "withdraw":
            suggestions.withdraw(db, user, row)
            flash(request, "Taken back.")
    except ServiceError as e:
        db.rollback()
        flash(request, e.message, "bad")
    return go(path)


@router.get("/b/{handle}/tags")
def booru_tags(request: Request, handle: str, q: str = "", kind: str = "", page: int = 1, user: User | None = Depends(current_user),
               db: Session = Depends(get_db)):
    booru, size, page = booru_at(request, db, user, handle), 100, max(page, 1)
    query = select(Tag).where(Tag.booru_id == booru.id, Tag.count > 0)
    if kind in tags.TYPES:
        query = query.where(Tag.type == kind)
    if name := tags.clean_name(q):
        query = query.where(Tag.name.contains(name, autoescape=True))
    if kind not in tags.TYPES:
        # Every kind at once: each its own list, the most used first, with a link to all of that kind.
        found = query.subquery()
        counts = dict(db.execute(select(found.c.type, func.count()).group_by(found.c.type)).all())
        groups = [(t, db.scalars(query.where(Tag.type == t).order_by(Tag.count.desc(), Tag.name).limit(GROUP_SIZE)).all(), counts[t])
                  for t in tags.TYPES if counts.get(t)]
        return render(request, "tags.html", user, booru=booru, groups=groups, q=q, kind="", group_size=GROUP_SIZE)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(query.order_by(Tag.count.desc(), Tag.name).limit(size).offset(size * (page - 1))).all()
    return render(request, "tags.html", user, booru=booru, rows=rows, q=q, kind=kind, page=page, total=total, size=size)


GROUP_SIZE = 60          # tags of each kind shown on the tags page, before "all of them"


@router.post("/b/{handle}/follow", dependencies=FORM)
def follow(request: Request, handle: str, action: str = Form("follow"), user: User = Depends(require_user), db: Session = Depends(get_db)):
    booru = booru_at(request, db, user, handle)
    if action == "follow":
        boorus.follow(db, user, booru)
        said = f"You follow {booru.title} now." if booru.local else f"Asked {booru.domain} to let you follow {booru.title}."
        flash(request, said, "done", undo=(f"{booru.path}/follow", {"action": "unfollow"}))
    else:
        boorus.unfollow(db, user, booru)
        flash(request, f"You don't follow {booru.title} any more.", "done", undo=(f"{booru.path}/follow", {"action": "follow"}))
    return go(booru.catalog)


@router.get("/b/{handle}/upload")
def upload_page(request: Request, handle: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    booru = booru_at(request, db, user, handle)
    boorus.may_upload(db, user, booru)
    return render(request, "upload.html", user, booru=booru, standing=boorus.standing(db, user, booru) if booru.local else None)


MOST_AT_ONCE = 50      # without the page's script; with it, each picture comes on its own


@router.post("/b/{handle}/upload", dependencies=FORM)
def upload(request: Request, handle: str, picture: list[UploadFile] = File(...), tag_text: str = Form("", alias="tags"),
           rating: str = Form(""), source: str = Form(""), description: str = Form(""), each: list[str] = Form([]),
           alone: str = Form(""), user: User = Depends(require_user), db: Session = Depends(get_db)):
    """One picture or several. `each`: more tags for each picture, in order. The page's script asks for JSON, one at a time."""
    booru = booru_at(request, db, user, handle)
    script = "application/json" in request.headers.get("accept", "")
    form = dict(tags=tag_text, rating=rating, source=source, description=description)
    if len(picture) > MOST_AT_ONCE:
        return render(request, "upload.html", user, status=400, booru=booru, form=form,
                      problem=f"That's more than {MOST_AT_ONCE} pictures. Send them in smaller groups.")
    results, numbers, status = [], [], 200
    for i, one in enumerate(picture):
        more = each[i] if i < len(each) else ""
        try:
            made = posts.upload(db, user, booru, one.file.read(settings.upload_max_bytes + 1), f"{tag_text} {more}", rating,
                                source, description)
        except ServiceError as e:
            db.rollback()
            if script:
                return JSONResponse({"problem": e.message}, status_code=e.status)
            if len(picture) == 1:
                return render(request, "upload.html", user, status=e.status, booru=booru, problem=e.message, form=form)
            results.append((one.filename or f"Picture {i + 1}", None, e.message))
            status = e.status
            continue
        like = []
        if isinstance(made, Proposal):
            go_to, note = "/sent", f"On its way to {booru.domain}."
        else:
            go_to, note = made.path, ("A moderator looks at it before it's shown." if made.status == "held" else "")
            from .. import alike
            like = [(p, d) for p, d in getattr(made, "look_alikes", []) if p.status == "live" and d <= alike.VERY]
            if like:
                note = (note + " " if note else "") + f"It looks {'just' if like[0][1] <= alike.SAME else 'very'} like post {like[0][0].number}."
        if script and not alone:
            return JSONResponse({"go": go_to, "number": None if isinstance(made, Proposal) else made.number, "note": note})
        if len(picture) == 1:
            if isinstance(made, Proposal):
                flash(request, f"Your picture is on its way to {booru.domain}.")
            elif made.status == "held":
                flash(request, "Thank you! A moderator looks at it before it's shown.")
            if like:
                flash(request, f"It looks {'just' if like[0][1] <= alike.SAME else 'very'} like post {like[0][0].number}, "
                               "which is here already. If it's a copy, you can remove yours from its page.")
            return JSONResponse({"go": go_to}) if script else go(go_to)
        results.append((one.filename or f"Picture {i + 1}", go_to, note))
        numbers.append(None if isinstance(made, Proposal) else made.number)
        status = 200
    if all(r[1] for r in results):                          # none went wrong: on to what was added
        return go(f"{booru.catalog}/{','.join(map(str, numbers))}" if None not in numbers else "/sent")
    return render(request, "upload.html", user, status=200 if any(r[1] for r in results) else status, booru=booru,
                  results=results, form=form)


# ---- running a booru -----------------------------------------------------------------------------------------


def moderated(request: Request, db: Session, user: User, handle: str) -> Booru:
    booru = booru_at(request, db, user, handle)
    boorus.must_moderate(db, user, booru)
    return booru


@router.get("/b/{handle}/settings")
def booru_settings_page(request: Request, handle: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    booru = moderated(request, db, user, handle)
    from .. import notes
    people = boorus.people(db, booru)
    from ..notices import reasons_of
    return render(request, "booru_settings.html", user, booru=booru, people=people, reasons=reasons_of(booru),
                  note_counts=notes.counts(db, booru, [r.user_id for r in people]),
                  used=posts.used(db, Post.booru_id == booru.id), digits=boorus.digits(db, booru),
                  css=request.session.pop("css_draft", None) or booru.css)


@router.post("/b/{handle}/css", dependencies=FORM)
def booru_css(request: Request, handle: str, css: str = Form(""), user: User = Depends(require_user), db: Session = Depends(get_db)):
    booru = moderated(request, db, user, handle)
    try:
        boorus.set_css(db, user, booru, css)
    except ServiceError as e:
        db.rollback()
        request.session["css_draft"] = css[:boorus.CSS_MOST + 1]          # so the work isn't lost
        flash(request, e.message, "bad")
        return go(f"{booru.path}/settings#css")
    flash(request, "Saved." if booru.css else "The CSS is gone.")
    return go(f"{booru.path}/settings#css")


@router.get("/b/{handle}/style.css")
def booru_style(handle: str, db: Session = Depends(get_db)):
    booru = db.scalar(select(Booru).where(Booru.local, Booru.deleted.is_(False), Booru.name == handle.lower()))
    if booru is None:
        raise HTTPException(404, "There's no such booru here")
    return Response(booru.css, media_type="text/css", headers={"Cache-Control": "public, max-age=31536000, immutable"})


@router.post("/b/{handle}/counter", dependencies=FORM)
def booru_counter(request: Request, handle: str, digit: list[UploadFile] = File([]), drop: bool = Form(False),
                  user: User = Depends(require_user), db: Session = Depends(get_db)):
    booru = moderated(request, db, user, handle)
    if drop:
        boorus.drop_digits(db, user, booru)
        flash(request, "The counter shows plain digits again.")
    else:
        boorus.set_digits(db, user, booru, [(d.filename or "", d.file.read(files.DIGIT_MOST + 1)) for d in digit if d.filename])
        flash(request, "Saved. The counter is on the booru's front page.")
    return go(f"{booru.path}/settings#counter")


@router.post("/b/{handle}/settings", dependencies=FORM)
def booru_settings(request: Request, handle: str, title: str = Form(""), description: str = Form(""), rules: str = Form(""),
                   accent: str = Form(""), max_rating: str = Form("safe"), upload_policy: str = Form("review"),
                   comment_policy: str = Form("anyone"), listed: bool = Form(False), remote_votes: bool = Form(False),
                   posts_per_page: str | None = Form(None), page_size_sent: bool = Form(False),
                   drop_logo: bool = Form(False),
                   logo: UploadFile | None = File(None), user: User = Depends(require_user), db: Session = Depends(get_db)):
    booru = moderated(request, db, user, handle)
    boorus.update(db, user, booru, logo.file.read(2_000_001) if logo and logo.filename else None, drop_logo, title=title,
                  description=description, rules=rules, accent=accent, max_rating=max_rating, upload_policy=upload_policy,
                  comment_policy=comment_policy, listed=listed, remote_votes=remote_votes,
                  **({"posts_per_page": posts_per_page or ""} if page_size_sent or posts_per_page else {}))
    flash(request, "Saved.")
    return go(f"{booru.path}/settings")


@router.post("/b/{handle}/moderation", dependencies=FORM)
def booru_moderation(request: Request, handle: str, min_width: int = Form(0), min_height: int = Form(0), min_tags: int = Form(0),
                     need_source: bool = Form(False), flags_to_hide: int = Form(0), blocked_servers: str = Form(""),
                     turn_down_reasons: str = Form(""), user: User = Depends(require_user), db: Session = Depends(get_db)):
    booru = moderated(request, db, user, handle)
    changed = boorus.set_moderation(db, user, booru, min_width, min_height, min_tags, need_source, flags_to_hide, blocked_servers,
                                    turn_down_reasons)
    flash(request, "Saved." if changed else "Nothing changed.")
    return go(f"{booru.path}/settings#moderation")


@router.post("/b/{handle}/switches", dependencies=FORM)
def booru_switches(request: Request, handle: str, uploads_paused: bool = Form(False), comments_paused: bool = Form(False),
                   hold_all: bool = Form(False), notice: str = Form(""), blocked_words: str | None = Form(None),
                   user: User = Depends(require_user), db: Session = Depends(get_db)):
    booru = moderated(request, db, user, handle)
    changed = boorus.set_switches(db, user, booru, notice, blocked_words, uploads_paused=uploads_paused, comments_paused=comments_paused,
                                  hold_all=hold_all)
    flash(request, "Saved." if changed else "Nothing changed.")
    return go(f"{booru.path}/settings#emergency")


@router.get("/b/{handle}/banned-files")
def booru_banned_files(request: Request, handle: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    from .. import bans
    booru = moderated(request, db, user, handle)
    return render(request, "banned_files.html", user, booru=booru, rows=bans.listed(db, booru))


@router.post("/b/{handle}/banned-files", dependencies=FORM)
def booru_ban_file(request: Request, handle: str, picture: UploadFile | None = File(None), sha256: str = Form(""),
                   reason: str = Form(""), lift: int = Form(0), user: User = Depends(require_user), db: Session = Depends(get_db)):
    booru = moderated(request, db, user, handle)
    flash(request, ban_or_lift(db, user, booru, picture, sha256, reason, lift))
    return go(f"{booru.path}/banned-files")


def ban_or_lift(db: Session, user: User, booru: Booru | None, picture: UploadFile | None, sha256: str, reason: str, lift: int) -> str:
    from .. import bans
    from ..models import BannedFile
    if lift:
        row = db.get(BannedFile, lift)
        if row is None or row.booru_id != (booru.id if booru else row.booru_id):
            raise ServiceError("There's no such ban.", 404)
        bans.lift(db, user, row)
        return "Lifted. That picture can be posted again."
    data = picture.file.read(settings.upload_max_bytes + 1) if picture and picture.filename else None
    bans.add(db, user, booru, data, sha256, reason)
    return "Banned. Posts that already have it stay until they're removed."


@router.get("/b/{handle}/notes")
def booru_notes(request: Request, handle: str, who: str = "", user: User = Depends(require_user), db: Session = Depends(get_db)):
    from .. import notes
    booru = moderated(request, db, user, handle)
    person = _someone(db, who)
    return render(request, "notes.html", user, booru=booru, who=person, rows=notes.about(db, user, booru, person))


@router.post("/b/{handle}/notes", dependencies=FORM)
def booru_note(request: Request, handle: str, who: str = "", text: str = Form(""), drop: int = Form(0),
               user: User = Depends(require_user), db: Session = Depends(get_db)):
    booru = moderated(request, db, user, handle)
    person = _someone(db, who)
    note_or_drop(db, user, booru, person, text, drop)
    return go(f"{booru.path}/notes?who={quote(person.username + '@' + person.domain)}")


def note_or_drop(db: Session, user: User, booru: Booru | None, person: User, text: str, drop: int) -> None:
    from .. import notes
    from ..models import ModNote
    if drop:
        note = db.get(ModNote, drop)
        if note is None or note.about_id != person.id or note.booru_id != (booru.id if booru else None):
            raise ServiceError("There's no such note.", 404)
        notes.delete(db, user, note)
    else:
        notes.add(db, user, booru, person, text)


@router.get("/b/{handle}/cleanup")
def booru_cleanup_page(request: Request, handle: str, who: str = "", user: User = Depends(require_user), db: Session = Depends(get_db)):
    from .. import cleanup
    booru = moderated(request, db, user, handle)
    person = _someone(db, who)
    return render(request, "cleanup.html", user, who=person, booru=booru, plan=cleanup.plan(db, user, person, booru))


@router.post("/b/{handle}/cleanup", dependencies=FORM)
def booru_cleanup(request: Request, handle: str, who: str = "", reason: str = Form(""), ban_files: bool = Form(False),
                  stop_them: bool = Form(False), user: User = Depends(require_user), db: Session = Depends(get_db)):
    from .. import cleanup
    booru = moderated(request, db, user, handle)
    person = _someone(db, who)
    done = cleanup.carry_out(db, user, person, booru, reason, ban_files, stop_them)
    flash(request, f"Cleaned up after {person.handle}." + (" There's more: run it again." if done.more else ""))
    return go(f"{booru.path}/review")


def _someone(db: Session, who: str) -> User:
    from .. import accounts
    person = accounts.find_handle(db, who) if who else None
    if person is None or person.deleted:
        raise ServiceError("This server doesn't know anyone by that name.", 404)
    return person


@router.post("/b/{handle}/role", dependencies=FORM)
def set_role(request: Request, handle: str, who: str = Form(""), role: str = Form(""), days: int = Form(0),
             user: User = Depends(require_user), db: Session = Depends(get_db)):
    booru, person = moderated(request, db, user, handle), find_handle(db, who)
    if person is None or person.deleted:
        raise ServiceError("This server doesn't know anyone by that name.", 404)
    boorus.set_role(db, user, booru, person, role, days)
    flash(request, "Saved.")
    return go(f"{booru.path}/settings#people")


@router.post("/b/{handle}/delete", dependencies=FORM)
def delete_booru(request: Request, handle: str, confirm: str = Form(""), user: User = Depends(require_user), db: Session = Depends(get_db)):
    booru = moderated(request, db, user, handle)
    if confirm.strip().lower() != booru.name:
        raise ServiceError("To delete this booru, type its name.")
    boorus.delete_booru(db, user, booru)
    flash(request, "The booru and its pictures are deleted.")
    return go("/")


@router.get("/b/{handle}/review")
def review_page(request: Request, handle: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    booru = moderated(request, db, user, handle)
    from .. import notes
    held, talk = posts.waiting(db, booru), comments.waiting(db, booru)
    counts: dict[int, list] = {}
    standings = {p.uploader_id: boorus.standing(db, p.uploader, booru) for p in {p.uploader_id: p for p in held if p.uploader}.values()}
    for who in [p.uploader for p in held] + [c.author for c in talk]:
        if who is not None:
            counts.setdefault(who.id, [who, 0])[1] += 1
    from ..notices import reasons_of
    from .. import alike
    return render(request, "review.html", user, booru=booru, posts=held, tags_of={p.id: tags.of(db, p) for p in held},
                  reasons=reasons_of(booru), look_alikes={p.id: alike.near(db, p, alike.VERY)[:3] for p in held}, alike_words=alike.words,
                  comments=talk, flagged=len(flags.waiting(db, [booru.id])),
                  senders=sorted((tuple(v) for v in counts.values()), key=lambda v: -v[1]),
                  note_counts=notes.counts(db, booru, counts), standings=standings)


@router.post("/b/{handle}/review", dependencies=FORM)
def review_bulk(request: Request, handle: str, action: str = Form(""), reason: str = Form(""), post: list[int] = Form([]),
                comment: list[int] = Form([]), user: User = Depends(require_user), db: Session = Depends(get_db)):
    """Approve or turn down several at once."""
    booru = moderated(request, db, user, handle)
    if action not in ("approve", "remove"):
        raise ServiceError("Approve or turn down?")
    done = 0
    for number in post[:500]:
        found = posts.get(db, booru, number)
        if found is None or found.status != "held":
            continue
        posts.approve(db, user, found) if action == "approve" else posts.remove(db, user, found, reason, quiet=True)
        done += 1
    for comment_id in comment[:500]:
        found = db.get(Comment, comment_id)
        if found is None or found.status != "held" or found.post.booru_id != booru.id:
            continue
        comments.approve(db, user, found) if action == "approve" else comments.remove(db, user, found, quiet=True)
        done += 1
    if action == "remove" and done:
        boorus.log(db, booru, user, f"turned down {done} waiting" + (f": {reason.strip()[:300]}" if reason.strip() else ""))
        db.commit()
    flash(request, f"{'Approved' if action == 'approve' else 'Turned down'} {done}." if done else "Nothing was ticked.")
    return go(f"{booru.path}/review")


@router.get("/b/{handle}/alike")
def look_alikes(request: Request, handle: str, near: str = "very", user: User = Depends(require_user), db: Session = Depends(get_db)):
    """Pictures in the booru that look alike, in groups, for its moderators to keep one of."""
    from .. import alike
    from ..models import PostTag
    booru = moderated(request, db, user, handle)
    near = near if near in alike.NEAR else "very"
    found = alike.groups(db, booru, alike.NEAR[near])
    shown = found[:GROUPS_SHOWN]
    ids = [p.id for g in shown for p in g.posts]
    tag_counts = dict(db.execute(select(PostTag.post_id, func.count()).where(PostTag.post_id.in_(ids)).group_by(PostTag.post_id)).all())
    return render(request, "alike.html", user, booru=booru, groups=shown, more=len(found) - len(shown), near=near,
                  tag_counts=tag_counts, words=alike.words)


GROUPS_SHOWN = 40


@router.post("/b/{handle}/alike", dependencies=FORM)
def look_alikes_act(request: Request, handle: str, action: str = Form(""), keep: int = Form(0), post: list[int] = Form([]),
                    group: list[int] = Form([]), near: str = Form("very"), user: User = Depends(require_user),
                    db: Session = Depends(get_db)):
    """`group`: every post shown together; `post`: the ticked ones; `keep`: the one that stays."""
    from .. import alike
    booru = moderated(request, db, user, handle)
    back = link_to(f"{booru.path}/alike", near=near if near != "very" else None)
    members = [p for p in (posts.get(db, booru, n) for n in group[:100]) if p is not None and p.status in alike.LIVE]
    if action == "dismiss":
        alike.dismiss(db, booru, [p.id for p in members])
        flash(request, "Noted: they aren't copies. They won't be shown together again.", "done")
        return go(back)
    kept = next((p for p in members if p.number == keep), None)
    if kept is None:
        raise ServiceError("Choose the one to keep.")
    ticked = [p for p in members if p.number in post and p.id != kept.id]
    if not ticked:
        flash(request, "Tick the ones to remove, or to make children of the one you keep.", "bad")
        return go(back)
    if action == "remove":
        for copy in ticked:
            alike.fold_into(db, user, kept, copy)
            posts.remove(db, user, copy, f"A copy of post {kept.number}.", quiet=True, counts=False)
        boorus.log(db, booru, user, f"removed {many(len(ticked), 'copy', 'copies')} of post {kept.number}: "
                   + ", ".join(str(p.number) for p in ticked))
        db.commit()
        flash(request, f"Removed {', '.join(f'post {p.number}' for p in ticked)}. Post {kept.number} stays, with their favourites and tags.", "done")
    elif action == "children":
        for child in ticked:
            pools.set_parent(db, user, child, kept.number)
        alike.dismiss(db, booru, [kept.id] + [p.id for p in ticked])
        flash(request, f"{', '.join(f'Post {p.number}' for p in ticked)} {'is' if len(ticked) == 1 else 'are'} now "
                       f"{'a child' if len(ticked) == 1 else 'children'} of post {kept.number}.", "done")
    else:
        raise ServiceError("Remove them, or make them children?")
    return go(back)


@router.get("/b/{handle}/{number:int}/alike")
def post_look_alikes(request: Request, handle: str, number: int, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    """The posts in this booru that look like one."""
    from .. import alike
    post = post_at(request, db, user, handle, number)
    highest, moderator = search.seen_by(user), boorus.moderates(db, user, post.booru)
    if (post.hidden and not moderator) or (post.rating not in highest and not moderator and not (user and post.uploader_id == user.id)):
        raise ServiceError("You can't see this post.", 403)
    shown = [(p, d) for p, d in alike.near(db, post)
             if (p.status == "live" or moderator) and p.rating in highest and (not p.hidden or moderator)]
    return render(request, "post_alike.html", user, booru=post.booru, post=post, shown=shown, words=alike.words)


# ---- a post ----------------------------------------------------------------------------------------------------


@router.get("/b/{handle}/{number:int}")
def post_page(request: Request, handle: str, number: int, q: str = "", user: User | None = Depends(current_user),
              db: Session = Depends(get_db)):
    if wants_activitypub(request.headers.get("accept")):
        booru = db.scalar(select(Booru).where(Booru.local, Booru.name == handle.lower()))
        post = posts.get(db, booru, number) if booru else None
        if post is None or post.status == "held":
            raise HTTPException(404, "There's no such post")
        return tombstone(post.ap_id) if post.status == "removed" else ap(serialize.post_object(db, post))
    from .. import profiles
    post = post_at(request, db, user, handle, number, fresh=True)
    booru, highest = post.booru, search.seen_by(user)
    if post.hidden and not boorus.moderates(db, user, booru):
        raise ServiceError("This post is hidden while this booru's moderators look at the flags on it.", 403)
    found = tags.of(db, post)
    if post.rating not in highest and not (user and (post.uploader_id == user.id or boorus.moderates(db, user, booru))):
        return render(request, "gate.html", user, status=403 if user else 401, booru=booru, post=post)
    newer, older = search.beside(db, post, q, user) if post.status == "live" else (None, None)
    waiting = list(db.scalars(select(Proposal).where(Proposal.post_id == post.id, Proposal.author_id == user.id, Proposal.kind == "tags",
                                                     Proposal.status == "sending"))) if user and not booru.local else []
    parent = db.get(Post, post.parent_id) if post.parent_id else None
    in_pools = [(pool, *pools.beside(db, pool, post, highest)) for pool in pools.of_post(db, post)] if booru.local else []
    from .. import alike, artists
    moderator = boorus.moderates(db, user, booru)
    alikes = sum(1 for p, _ in alike.near(db, post) if (p.status == "live" or moderator) and p.rating in highest) if booru.local else 0
    talk = comments.on(db, post, user)
    return render(request, "post.html", user, booru=booru, post=post, tags=found, typed=tags.typed(found), q=q, newer=newer, alikes=alikes,
                  by_artists=artists.by_line(db, post),
                  parent=parent if parent and parent.status == "live" and parent.rating in highest else None,
                  parent_number=parent.number if parent and parent.status != "removed" else None,
                  children=pools.children(db, post, highest), in_pools=in_pools,
                  pool_choices=[p for p, _ in pools.listed(db, booru)[:100]] if user and booru.local else [],
                  older=older, comments=talk, comment_votes=comments.votes_of(db, user, talk), favourite=posts.is_favourite(db, user, post),
                  my_vote=posts.vote_of(db, user, post), may_vote=posts.may_vote(booru, user),
                  on_page=user is not None and post.id in profiles.showcase_ids(user), flags=flags.open_on(db, post) if booru.local else [],
                  moderates=boorus.moderates(db, user, booru), can_remove=posts.can_remove(db, user, post), waiting=waiting,
                  describes=bool(user) and (not booru.local or posts.may_describe(db, user, post)),
                  alt=f"Post {post.number}: " + ", ".join(t.name.replace("_", " ") for t in found[:30]))


@router.post("/b/{handle}/{number:int}/edit", dependencies=FORM)
def edit(request: Request, handle: str, number: int, tag_text: str = Form("", alias="tags"), before: str = Form(""),
         rating: str = Form(""), source: str | None = Form(None), description: str | None = Form(None), q: str = Form(""),
         user: User = Depends(require_user), db: Session = Depends(get_db)):
    post = post_at(request, db, user, handle, number)
    sent = posts.edit(db, user, post, tag_text, before, rating or post.rating, post.source if source is None else source,
                      post.description if description is None else description)
    flash(request, f"Your changes are on their way to {post.booru.domain}." if sent else "Saved.")
    return go(link_to(post.path, q=q))


@router.post("/b/{handle}/{number:int}/favourite", dependencies=FORM)
def favourite(request: Request, handle: str, number: int, action: str = Form("add"), q: str = Form(""),
              user: User = Depends(require_user), db: Session = Depends(get_db)):
    post = post_at(request, db, user, handle, number)
    if action == "add":
        posts.favourite(db, user, post)
        flash(request, "Added to your favourites.", "done", undo=(f"{post.path}/favourite", {"action": "remove", "q": q}))
    else:
        posts.unfavourite(db, user, post)
        flash(request, "Taken out of your favourites.", "done", undo=(f"{post.path}/favourite", {"action": "add", "q": q}))
    return go(link_to(post.path, q=q))


@router.post("/b/{handle}/{number:int}/vote", dependencies=FORM)
def vote(request: Request, handle: str, number: int, value: int = Form(0), q: str = Form(""), user: User = Depends(require_user),
         db: Session = Depends(get_db)):
    post = post_at(request, db, user, handle, number)
    posts.vote(db, user, post, value)
    return go(link_to(post.path, q=q))


@router.get("/b/{handle}/{number:int}/flag")
def flag_page(request: Request, handle: str, number: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    post = post_at(request, db, user, handle, number)
    if not post.booru.local:
        return go(f"{post.path}/report")
    return render(request, "flag.html", user, booru=post.booru, post=post, flags=flags.open_on(db, post),
                  kept=flags.last_kept(db, post))


@router.post("/b/{handle}/{number:int}/flag", dependencies=FORM)
def flag(request: Request, handle: str, number: int, reason: str = Form(""), user: User = Depends(require_user),
         db: Session = Depends(get_db)):
    post = post_at(request, db, user, handle, number)
    flags.add(db, user, post, reason)
    flash(request, "Flagged. A moderator will remove the post or keep it.")
    return go(post.path)


@router.post("/b/{handle}/{number:int}/flags", dependencies=FORM)
def resolve_flags(request: Request, handle: str, number: int, action: str = Form(""), note: str = Form(""), back: str = Form(""),
                  user: User = Depends(require_user), db: Session = Depends(get_db)):
    post = post_at(request, db, user, handle, number)
    flags.resolve(db, user, post, keep=action != "remove", note=note)
    flash(request, "The post is removed." if action == "remove" else "Kept. The flags are closed.")
    return go(safe_path(back) if back else (post.booru.path if action == "remove" else post.path))


@router.get("/b/{handle}/flags")
def flag_list(request: Request, handle: str, closed: bool = False, user: User | None = Depends(current_user),
              db: Session = Depends(get_db)):
    booru = booru_at(request, db, user, handle)
    rows = flags.of_booru(db, booru, shown_open=not closed)
    seen = search.seen_by(user)
    return render(request, "flags.html", user, booru=booru, rows=rows, closed=closed, seen=seen)


@router.post("/b/{handle}/flags", dependencies=FORM)
def flags_bulk(request: Request, handle: str, action: str = Form(""), note: str = Form(""), post: list[int] = Form([]),
               user: User = Depends(require_user), db: Session = Depends(get_db)):
    booru = moderated(request, db, user, handle)
    done = 0
    for number in dict.fromkeys(post[:500]):
        found = posts.get(db, booru, number)
        if found is not None and found.status == "live" and flags.open_on(db, found):
            flags.resolve(db, user, found, keep=action != "remove", note=note)
            done += 1
    flash(request, f"{'Removed' if action == 'remove' else 'Kept'} {many(done, 'post', 'posts')}." if done else "Nothing was ticked.")
    return go(f"{booru.path}/flags")


@router.post("/b/{handle}/{number:int}/showcase", dependencies=FORM)
def showcase(request: Request, handle: str, number: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    from .. import profiles
    post = post_at(request, db, user, handle, number)
    on = profiles.toggle_showcase(db, user, post)
    flash(request, "It's on your page now." if on else "Taken off your page.", "done", undo=(f"{post.path}/showcase", {}))
    return go(post.path)


@router.post("/b/{handle}/{number:int}/comment", dependencies=FORM)
def comment(request: Request, handle: str, number: int, text: str = Form(""), reply_to: str = Form(""),
            user: User = Depends(require_user), db: Session = Depends(get_db)):
    post = post_at(request, db, user, handle, number)
    made = comments.write(db, user, post, text, reply_to or None)
    if made.status == "held":
        flash(request, "Thank you! A moderator looks at newcomers' first comment before it's shown.")
    return go(f"{post.path}#c{made.id}")


@router.get("/b/{handle}/{number:int}/report")
def report_page(request: Request, handle: str, number: int, comment: int | None = None, user: User | None = Depends(current_user),
                db: Session = Depends(get_db)):
    post = post_at(request, db, user, handle, number)
    return render(request, "report.html", user, booru=post.booru, post=post, comment=comment)


@router.post("/b/{handle}/{number:int}/report", dependencies=FORM)
def report(request: Request, handle: str, number: int, kind: str = Form(""), text: str = Form(""), comment: int | None = Form(None),
           user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    """No account needed: whoever is in a picture may not have one."""
    post = post_at(request, db, user, handle, number)
    if not ratelimit.reports.allow((address(request),)):
        raise ServiceError("You've sent many reports in a short time. Try again in an hour.", 429)
    about = db.get(Comment, comment) if comment else None
    reports.add(db, post, kind, text, user, about if about is not None and about.post_id == post.id else None)
    flash(request, "Thank you. The moderators and the server's admins will look at it.")
    return go(post.booru.path)


@router.post("/b/{handle}/{number:int}/approve", dependencies=FORM)
def approve(request: Request, handle: str, number: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    post = post_at(request, db, user, handle, number)
    posts.approve(db, user, post)
    flash(request, f"Approved post {post.number}.", "done")
    return go(f"{post.booru.path}/review")


@router.post("/b/{handle}/{number:int}/remove", dependencies=FORM)
def remove(request: Request, handle: str, number: int, reason: str = Form(""), other: str = Form(""), ban: str = Form(""),
           back: str = Form(""), user: User = Depends(require_user), db: Session = Depends(get_db)):
    """`reason`: one of the booru's reasons, from its button; `other`: typed in."""
    post = post_at(request, db, user, handle, number)
    held = post.status == "held"
    posts.remove(db, user, post, reason.strip() or other, ban)
    if held and post.status == "removed":
        flash(request, f"Turned down post {post.number}." + (" Whoever sent it is told why." if (reason.strip() or other.strip()) else ""), "done")
    else:
        flash(request, "The post is removed." if post.status == "removed" else f"{post.booru.domain} has been asked to remove it.")
    return go(safe_path(back) if back else post.booru.path)


@router.post("/b/{handle}/{number:int}/lock", dependencies=FORM)
def lock(request: Request, handle: str, number: int, locked: bool = Form(False), user: User = Depends(require_user),
         db: Session = Depends(get_db)):
    post = post_at(request, db, user, handle, number)
    posts.lock(db, user, post, locked)
    return go(post.path)


@router.get("/b/{handle}/{number:int}/history")
def history(request: Request, handle: str, number: int, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    post = post_at(request, db, user, handle, number)
    if not post.booru.local:
        return RedirectResponse(f"{post.ap_id}/history")
    return render(request, "history.html", user, booru=post.booru, post=post, rows=posts.history(db, post))


@router.post("/b/{handle}/{number:int}/undo", dependencies=FORM)
def undo(request: Request, handle: str, number: int, change: int = Form(0), user: User = Depends(require_user),
         db: Session = Depends(get_db)):
    post, row = post_at(request, db, user, handle, number), db.get(TagChange, change)
    if row is None or row.post_id != post.id:
        raise ServiceError("There's no such change.", 404)
    posts.undo(db, user, row)
    return go(f"{post.path}/history")


# ---- comments ----------------------------------------------------------------------------------------------------


@router.get("/comment/{token}")
def comment_at(request: Request, token: str, db: Session = Depends(get_db)) -> Response:
    """A comment by someone here, which may be on a post elsewhere."""
    row = db.scalar(select(Comment).where(Comment.ap_id == f"{urls.base()}/comment/{token}"))
    if row is None or (row.status == "held" and row.post.booru.local):
        raise HTTPException(404, "There's no such comment.")
    if wants_activitypub(request.headers.get("accept")):
        return comment_response(row)
    return go(f"{row.post.path}#c{row.id}")


@router.post("/b/{handle}/{number:int}/comments/{comment_id:int}/vote", dependencies=FORM)
def vote_on_comment(request: Request, handle: str, number: int, comment_id: int, value: int = Form(0), q: str = Form(""),
                    user: User = Depends(require_user), db: Session = Depends(get_db)):
    post = post_at(request, db, user, handle, number)
    row = db.get(Comment, comment_id)
    if row is None or row.post_id != post.id or row.status == "removed":
        raise HTTPException(404, "There's no such comment.")
    comments.vote(db, user, row, value)
    return go(link_to(post.path, q=q) + f"#c{row.id}")


@router.post("/comments/{comment_id}/{action}", dependencies=FORM)
def moderate_comment(comment_id: int, action: str, back: str = Form(""), user: User = Depends(require_user), db: Session = Depends(get_db)):
    row = db.get(Comment, comment_id)
    if row is None or action not in ("approve", "remove"):
        raise HTTPException(404, "There's no such comment.")
    comments.approve(db, user, row) if action == "approve" else comments.remove(db, user, row)
    return go(safe_path(back) if back else row.post.path)

