"""Accounts, what people choose to see, and the admin's page."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import accounts, boorus, captcha, ratelimit, reports, tags
from ..config import settings
from ..db import get_db
from ..errors import ServiceError
from ..models import BlockedServer, Booru, LogEntry, Proposal, Report, User
from ..text import DOMAIN_RE
from .deps import FORM, MODES, address, current_user, flash, render, require_user, safe_path, start_session

router = APIRouter()


def back_to(path: str | None) -> RedirectResponse:
    return RedirectResponse(safe_path(path), status_code=303)


@router.get("/register")
def register_page(request: Request, user: User | None = Depends(current_user)):
    if user:
        return back_to("/")
    if settings.captcha:
        request.session["captcha"] = captcha.new_challenge()
    return render(request, "register.html", user)


@router.get("/captcha.png")
def captcha_image(request: Request):
    data = captcha.image_png(request.session.get("captcha") or "")
    if data is None:
        raise HTTPException(404, "Reload the page for a new picture.")
    return Response(data, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.post("/register", dependencies=FORM)
def register(request: Request, username: str = Form(""), password: str = Form(""), answer: str = Form(""),
             agree: bool = Form(False), db: Session = Depends(get_db)):
    def again(message: str, status: int = 400):
        if settings.captcha:
            request.session["captcha"] = captcha.new_challenge()
        return render(request, "register.html", None, status=status, problem=message, username=username)
    if not settings.open_signups:
        raise ServiceError("This server doesn't take new accounts at the moment.", 403)
    if not agree:
        return again("Agree to the rules first.")
    if settings.captcha and not captcha.check(request.session.pop("captcha", None), answer):
        return again("The letters didn't match the picture. Here's a new one.")
    if wait := ratelimit.signups.wait((address(request),)):
        raise ServiceError(f"There were many sign-ups from your network. Try again in {ratelimit.minutes(wait)}.", 429, wait)
    try:
        user = accounts.register(db, username, password)
    except ServiceError as e:
        return again(e.message, e.status)
    ratelimit.signups.count((address(request),))
    start_session(request, user)
    flash(request, f"Welcome, {user.username}!" + (" You're the first here, so you're the admin." if user.is_admin else ""))
    return back_to("/")


@router.get("/login")
def login_page(request: Request, next: str = "/", user: User | None = Depends(current_user)):
    return back_to(next) if user else render(request, "login.html", user, next=safe_path(next))


@router.post("/login", dependencies=FORM)
def login(request: Request, username: str = Form(""), password: str = Form(""), next: str = Form("/"), db: Session = Depends(get_db)):
    name, where = username.strip().lower().lstrip("@"), address(request)
    if wait := max(ratelimit.wrong_passwords_account.wait((name, where)), ratelimit.wrong_passwords_address.wait((where,))):
        raise ServiceError(f"Too many wrong passwords. Try again in {ratelimit.minutes(wait)}.", 429, wait)
    user = accounts.log_in(db, name, password)
    if user is None:
        ratelimit.wrong_passwords_account.count((name, where))
        ratelimit.wrong_passwords_address.count((where,))
        return render(request, "login.html", None, status=400, problem="That name and password don't go together.",
                      username=username, next=safe_path(next))
    start_session(request, user)
    return back_to(next)


@router.post("/logout", dependencies=FORM)
def logout(request: Request):
    request.session.clear()
    return back_to("/")


@router.post("/mode", dependencies=FORM)
def choose_mode(request: Request, mode: str = Form("auto"), back: str = Form("/")):
    response = back_to(back)
    if mode in MODES:
        response.set_cookie("mode", mode, max_age=365 * 86400, samesite="lax", httponly=True, secure=settings.secure_cookies)
    return response


@router.get("/settings")
def settings_page(request: Request, user: User = Depends(require_user)):
    return render(request, "settings.html", user)


@router.post("/settings/profile", dependencies=FORM)
def save_profile(request: Request, display_name: str = Form(""), bio: str = Form(""), user: User = Depends(require_user),
                 db: Session = Depends(get_db)):
    accounts.update_profile(db, user, display_name, bio)
    flash(request, "Saved.")
    return back_to("/settings")


@router.post("/settings/view", dependencies=FORM)
def save_view(request: Request, rating: str = Form("safe"), adult: bool = Form(False), hidden_tags: str = Form(""),
              user: User = Depends(require_user), db: Session = Depends(get_db)):
    accounts.choose_what_to_see(db, user, rating, adult, hidden_tags)
    flash(request, "Saved.")
    return back_to("/settings")


@router.post("/settings/password", dependencies=FORM)
def save_password(request: Request, old: str = Form(""), new: str = Form(""), user: User = Depends(require_user),
                  db: Session = Depends(get_db)):
    accounts.change_password(db, user, old, new)
    start_session(request, user)
    flash(request, "Your password is changed, and every other device is logged out.")
    return back_to("/settings")


@router.post("/settings/delete", dependencies=FORM)
def delete_account(request: Request, password: str = Form(""), user: User = Depends(require_user), db: Session = Depends(get_db)):
    accounts.delete_account(db, user, password)
    request.session.clear()
    flash(request, "Your account is deleted.")
    return back_to("/")


@router.get("/sent")
def sent_page(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    """What this person sent to boorus on other servers."""
    rows = db.scalars(select(Proposal).where(Proposal.author_id == user.id).order_by(Proposal.id.desc()).limit(100))
    return render(request, "sent.html", user, rows=list(rows))


# ---- moderators and admins --------------------------------------------------------------------------------


@router.get("/reports")
def reports_page(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    from .deps import boorus_of
    from .. import comments, posts
    mine = db.scalars(select(Booru).where(Booru.id.in_(boorus_of(user))).order_by(Booru.title)).all()
    queues = [(b, len(posts.waiting(db, b)) + len(comments.waiting(db, b))) for b in mine]
    return render(request, "reports.html", user, rows=reports.waiting(db, user), queues=queues)


@router.post("/reports/{report_id}/close", dependencies=FORM)
def close_report(report_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    if (report := db.get(Report, report_id)) is None:
        raise HTTPException(404, "There's no such report.")
    reports.close(db, user, report)
    return back_to("/reports")


def require_admin(user: User = Depends(require_user)) -> User:
    if not user.is_admin:
        raise ServiceError("Only admins can do that.", 403)
    return user


@router.get("/admin")
def admin_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    from ..posts import used
    people = db.scalars(select(User).where(User.local, User.is_bot.is_(False), User.deleted.is_(False))
                        .order_by(User.id.desc()).limit(100)).all()
    return render(request, "admin.html", user, people=people, blocked=db.scalars(select(BlockedServer).order_by(BlockedServer.domain)).all(),
                  total=db.scalar(select(func.count()).select_from(User).where(User.local, User.is_bot.is_(False), User.deleted.is_(False))),
                  used=used(db), forbidden=sorted(tags.forbidden()),
                  missing=[t for t in tags.DEFAULT_FORBIDDEN if t not in tags.forbidden()])


@router.post("/admin/rating", dependencies=FORM)
def admin_rating(request: Request, rating: str = Form(""), user: User = Depends(require_admin), db: Session = Depends(get_db)):
    lowered = boorus.set_server_rating(db, user, rating)
    flash(request, f"Posts here can now be rated up to {rating}."
          + (f" {lowered} {'booru that allowed more was' if lowered == 1 else 'boorus that allowed more were'} brought down to it." if lowered else ""))
    return back_to("/admin#rating")


@router.post("/admin/forbidden", dependencies=FORM)
def admin_forbidden(request: Request, forbidden: str = Form(""), defaults: bool = Form(False), user: User = Depends(require_admin),
                    db: Session = Depends(get_db)):
    from ..tags import DEFAULT_FORBIDDEN
    added, removed = boorus.set_forbidden_tags(db, user, " ".join(DEFAULT_FORBIDDEN) if defaults else forbidden)
    said = [f"Added {', '.join(added)}." if added else "", f"Took off {', '.join(removed)}." if removed else ""]
    flash(request, " ".join(s for s in said if s) or "Nothing changed.")
    return back_to("/admin#forbidden")


@router.post("/admin/person", dependencies=FORM)
def admin_person(request: Request, who: str = Form(""), action: str = Form(""), user: User = Depends(require_admin),
                 db: Session = Depends(get_db)):
    person = accounts.find_handle(db, who)
    if person is None or person.deleted:
        raise ServiceError("This server doesn't know anyone by that name.", 404)
    if action in ("suspend", "restore"):
        accounts.suspend(db, user, person, action == "suspend")
    elif action == "admin" and person.local:
        person.is_admin = True
        boorus.log(db, None, user, f"made {person.handle} an admin")
        db.commit()
    flash(request, "Done.")
    return back_to("/admin")


@router.post("/admin/server", dependencies=FORM)
def admin_server(request: Request, domain: str = Form(""), action: str = Form("block"), user: User = Depends(require_admin),
                 db: Session = Depends(get_db)):
    domain = domain.strip().lower()
    row = db.get(BlockedServer, domain)
    if action == "block":
        if not DOMAIN_RE.fullmatch(domain) or domain == settings.domain:
            raise ServiceError("Give the server's name, like example.com.")
        if row is None:
            db.add(BlockedServer(domain=domain))
            for booru in db.scalars(select(Booru).where(Booru.local.is_(False))):
                if booru.domain.split(":")[0] == domain or booru.domain.split(":")[0].endswith(f".{domain}"):
                    booru.deleted = True            # out of sight. Its details are fetched again if it's unblocked
                    booru.fetched_at = None
            boorus.log(db, None, user, f"blocked the server {domain}")
    elif row is not None:
        db.delete(row)
        boorus.log(db, None, user, f"unblocked the server {domain}")
    db.commit()
    flash(request, "Done.")
    return back_to("/admin")


@router.get("/log")
def log_page(request: Request, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(LogEntry).order_by(LogEntry.id.desc()).limit(200)).all()
    return render(request, "log.html", user, rows=rows)
