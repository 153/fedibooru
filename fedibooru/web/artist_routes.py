"""Artist pages. See artists.py."""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from .. import artists, boorus, search
from ..db import get_db
from ..errors import ServiceError
from ..models import Artist, ArtistClaim, Booru, User
from .account_routes import require_admin
from .deps import FORM, current_user, flash, render, require_user

router = APIRouter()


def go(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


def path_of(name: str) -> str:
    return "/artist/" + quote(name)


def found(db: Session, name: str) -> Artist:
    artist = artists.find(db, name)
    if artist is None:
        raise ServiceError("There's no page for that artist yet.", 404)
    return artist


@router.get("/artists")
def artist_list(request: Request, q: str = "", start: str = "", user: User | None = Depends(current_user),
                db: Session = Depends(get_db)):
    return render(request, "artists.html", user, rows=artists.listed(db, start, q), q=q, start=start)


@router.get("/artist/{name}")
def artist_page(request: Request, name: str, edit: bool = False, user: User | None = Depends(current_user),
                db: Session = Depends(get_db)):
    artist = artists.find(db, name)
    clean = artists.clean(name)
    if not clean:
        raise ServiceError("That isn't an artist's name.", 404)
    if artist is not None and artist.name != clean:
        return go(path_of(artist.name) + ("?edit=true" if edit else ""))
    ratings = search.seen_by(user)
    places = artists.boorus_of(db, artist, clean, ratings)
    if artist is None and not places and not edit:
        raise ServiceError("There's no artist by that name here.", 404)
    why_not = artists.may_edit(db, user, artist)
    return render(request, "artist.html", user, artist=artist, artist_name=clean, places=places,
                  posts=artists.work(db, artist, clean, ratings), editing=edit and not why_not, why_not=why_not,
                  theirs=artists.is_theirs(artist, user),
                  unlinked_boorus=[db.get(Booru, i) for i in sorted(artists.unlinked(db, artist))] if artist else [],
                  claimed=artists.has_claimed(db, user, artist))


@router.post("/artist/{name}", dependencies=FORM)
def save(request: Request, name: str, new_name: str = Form(""), other_names: str = Form(""), about: str = Form(""),
         label: list[str] = Form([]), value: list[str] = Form([]), account: str = Form(""), note: str = Form(""),
         user: User = Depends(require_user), db: Session = Depends(get_db)):
    artist = artists.find(db, name)
    saved = artists.save(db, user, new_name or name, other_names, about, label, value, account, note, artist=artist)
    return go(path_of(saved.name))


@router.get("/artist/{name}/history")
def history(request: Request, name: str, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    artist = found(db, name)
    return render(request, "artist_history.html", user, artist=artist, rows=artists.history(db, artist),
                  may_edit=not artists.may_edit(db, user, artist))


@router.post("/artist/{name}/revert", dependencies=FORM)
def revert(name: str, version: int = Form(0), user: User = Depends(require_user), db: Session = Depends(get_db)):
    artist = artists.revert(db, user, found(db, name), version)
    return go(path_of(artist.name))


@router.post("/artist/{name}/manage", dependencies=FORM)
def manage(request: Request, name: str, action: str = Form(""), reason: str = Form(""), booru: str = Form(""),
           user: User = Depends(require_user), db: Session = Depends(get_db)):
    artist = found(db, name)
    if action in ("lock", "unlock"):
        artists.set_locked(db, user, artist, action == "lock")
    elif action in ("dnp", "allow"):
        artists.set_dnp(db, user, artist, action == "dnp", reason)
    elif action in ("unlink", "link"):
        place = boorus.find(db, booru)
        if place is None:
            raise ServiceError("There's no such booru here.", 404)
        artists.set_unlinked(db, user, artist, place, action == "unlink")
    elif action == "unclaim":
        artists.unclaim(db, user, artist)
    elif action == "claim":
        artists.claim(db, user, artist, reason)
        flash(request, "Sent. The admins will look at it, and may write to you.")
    else:
        raise ServiceError("Choose what to do.")
    return go(path_of(artist.name))


@router.get("/admin/artists")
def claims_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    return render(request, "artist_claims.html", user, rows=artists.claims(db))


@router.post("/admin/artists/{claim_id}", dependencies=FORM)
def decide(claim_id: int, action: str = Form(""), user: User = Depends(require_admin), db: Session = Depends(get_db)):
    row = db.get(ArtistClaim, claim_id)
    if row is None:
        raise ServiceError("There's no such claim.", 404)
    artists.decide(db, user, row, action == "approve")
    return go("/admin/artists")
