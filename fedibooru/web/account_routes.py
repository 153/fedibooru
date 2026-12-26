"""Accounts, what people choose to see, and the admin's page."""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import accounts, boorus, captcha, ratelimit, reports, sitesettings, subdomains, tags, themes
from ..config import settings
from ..db import get_db
from ..errors import ServiceError
from ..models import BlockedServer, Booru, LogEntry, Proposal, Report, User
from ..text import DOMAIN_RE
from .deps import (ACCENT_COOKIE, FORM, THEME_COOKIE, address, current_user, flash, many, render, require_user, safe_path,
                   start_session)

router = APIRouter()


def back_to(path: str | None) -> RedirectResponse:
    return RedirectResponse(safe_path(path), status_code=303)


@router.get("/register")
def register_page(request: Request, invite: str = "", user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    from .. import invites
    if user:
        return back_to("/")
    if settings.captcha:
        request.session["captcha"] = captcha.new_challenge()
    found = invites.find(db, invite) if invite else None
    return render(request, "register.html", user, invite=found, bad_invite=bool(invite) and found is None)


@router.get("/captcha.png")
def captcha_image(request: Request):
    data = captcha.image_png(request.session.get("captcha") or "")
    if data is None:
        raise HTTPException(404, "Reload the page for a new picture.")
    return Response(data, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.post("/register", dependencies=FORM)
def register(request: Request, username: str = Form(""), password: str = Form(""), answer: str = Form(""),
             agree: bool = Form(False), invite: str = Form(""), db: Session = Depends(get_db)):
    from .. import invites
    found = invites.find(db, invite) if invite else None

    def again(message: str, status: int = 400):
        if settings.captcha:
            request.session["captcha"] = captcha.new_challenge()
        return render(request, "register.html", None, status=status, problem=message, username=username, invite=found)
    if invite and found is None:
        raise ServiceError("That invite has been used up, has run out, or was taken back.", 403)
    if not settings.open_signups and found is None:
        raise ServiceError("This server doesn't take new accounts at the moment.", 403)
    from .. import addresses
    if found is None and addresses.is_blocked(db, address(request)):
        raise ServiceError("This server doesn't take new accounts from your network. You can still join with an invite link.", 403)
    if not agree:
        return again("Agree to the rules first.")
    if settings.captcha and not captcha.check(request.session.pop("captcha", None), answer):
        return again("The letters didn't match the picture. Here's a new one.")
    if wait := ratelimit.signups.wait((address(request),)):
        raise ServiceError(f"There were many sign-ups from your network. Try again in {ratelimit.minutes(wait)}.", 429, wait)
    try:
        if found is not None and not invites.use(db, found):
            raise ServiceError("That invite has just been used up.", 403)
        user = accounts.register(db, username, password, found.id if found else None, address(request))
    except ServiceError as e:
        db.rollback()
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
    from .. import addresses
    addresses.logged_in(db, user, where)
    start_session(request, user)
    return back_to(next)


@router.post("/logout", dependencies=FORM)
def logout(request: Request):
    request.session.clear()
    return back_to("/")


@router.post("/theme", dependencies=FORM)
def choose_look(request: Request, theme: str = Form(""), accent: str = Form(""), accent_custom: str = Form(""),
                accent_was: str | None = Form(None),
                accent_reset: bool = Form(False), own_look: str | None = Form(None), back: str = Form("/"),
                user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    """The theme and accent, from the footer and the settings page. Saved on the account, or in cookies when logged out.
    The footer's colour box always has a colour in it, so the accent only changes when it differs from `accent_was`.
    `own_look` ("true" or "false") comes from the settings page."""
    if accent == "custom":                                          # the settings page's own colour
        accent = accent_custom
    chosen = themes.valid(theme) if theme else None
    if theme and chosen is None:
        raise ServiceError("There's no such theme.")
    if accent_reset or accent == "theme":
        colour: str | None = ""
    elif accent and accent.lstrip("#").lower() != (accent_was or "").lstrip("#").lower():
        colour = themes.valid_accent(accent)
        if colour is None:
            raise ServiceError("Colours look like #3d7cff.")
    else:
        colour = None                                               # unchanged
    response = back_to(back)
    if user is not None and user.local:
        if chosen:
            user.theme = chosen
        if colour is not None:
            user.accent = colour
        if own_look is not None:
            user.own_look = own_look == "true"
        db.commit()
        return response
    keep = {"max_age": 400 * 86400, "httponly": True, "samesite": "lax", "secure": settings.secure_cookies, "domain": subdomains.cookie_domain()}
    if chosen:
        response.set_cookie(subdomains.cookie_name(THEME_COOKIE), chosen, **keep)
        response.delete_cookie("mode")
    if colour:
        response.set_cookie(subdomains.cookie_name(ACCENT_COOKIE), colour, **keep)
    elif colour == "":
        response.delete_cookie(subdomains.cookie_name(ACCENT_COOKIE), httponly=True, samesite="lax", secure=settings.secure_cookies,
                               domain=subdomains.cookie_domain())
    return response


@router.get("/accent/{hex6}.css")
def accent_stylesheet(hex6: str):
    """A person's own accent colour, made readable on each theme."""
    if themes.valid_accent(hex6) != hex6:
        raise HTTPException(404, "There's no such colour.")
    return Response(themes.accent_css(hex6), media_type="text/css", headers={"Cache-Control": "public, max-age=31536000, immutable"})


@router.get("/settings")
def settings_page(request: Request, user: User = Depends(require_user)):
    return render(request, "settings.html", user)


@router.post("/settings/profile", dependencies=FORM)
def save_profile(request: Request, display_name: str = Form(""), bio: str = Form(""), back: str = Form("/settings/page"),
                 user: User = Depends(require_user), db: Session = Depends(get_db)):
    accounts.update_profile(db, user, display_name, bio)
    flash(request, "Saved.")
    return back_to(safe_path(back) + "#about")


@router.get("/settings/page")
def page_settings(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    from .. import profiles
    from ..boorus import ACCENTS
    from ..config import RATINGS
    return render(request, "page_settings.html", user, showcase=profiles.showcased(db, user, list(RATINGS)),
                  most=profiles.MOST_SHOWCASE, ACCENTS=ACCENTS)


@router.post("/settings/page/pictures", dependencies=FORM)
def page_pictures(request: Request, avatar: UploadFile | None = File(None), banner: UploadFile | None = File(None),
                  drop_avatar: bool = Form(False), drop_banner: bool = Form(False), user: User = Depends(require_user),
                  db: Session = Depends(get_db)):
    from .. import profiles
    profiles.set_pictures(db, user, avatar.file.read(2_000_001) if avatar and avatar.filename else None,
                          banner.file.read(5_000_001) if banner and banner.filename else None, drop_avatar, drop_banner)
    flash(request, "Saved.")
    return back_to("/settings/page#pictures")


@router.post("/settings/page/links", dependencies=FORM)
def page_links(request: Request, label: list[str] = Form([]), value: list[str] = Form([]), user: User = Depends(require_user),
               db: Session = Depends(get_db)):
    from .. import profiles
    profiles.set_links(db, user, label, value)
    flash(request, "Saved.")
    return back_to("/settings/page#links")


@router.post("/settings/page/look", dependencies=FORM)
def page_look(request: Request, page_accent: str = Form(""), show_favourites: bool = Form(False), user: User = Depends(require_user),
              db: Session = Depends(get_db)):
    from .. import profiles
    profiles.set_look(db, user, page_accent, show_favourites)
    flash(request, "Saved.")
    return back_to("/settings/page#look")


@router.post("/settings/page/css", dependencies=FORM)
def page_css(request: Request, css: str = Form(""), user: User = Depends(require_user), db: Session = Depends(get_db)):
    from .. import profiles
    profiles.set_css(db, user, css)
    flash(request, "Saved." if user.page_css else "The CSS is gone.")
    return back_to("/settings/page#css")


@router.post("/settings/page/showcase", dependencies=FORM)
def page_showcase(request: Request, post_id: int = Form(0), action: str = Form(""), user: User = Depends(require_user),
                  db: Session = Depends(get_db)):
    from .. import profiles
    from ..models import Post
    if action == "remove":
        post = db.get(Post, post_id)
        if post is not None and post_id in profiles.showcase_ids(user):
            profiles.toggle_showcase(db, user, post)
    elif action in ("up", "down"):
        profiles.move_in_showcase(db, user, post_id, -1 if action == "up" else 1)
    return back_to("/settings/page#showcase")


@router.get("/u/{name}/style.css")
def person_style(name: str, db: Session = Depends(get_db)):
    who = accounts.find_local(db, name)
    if who is None or who.deleted:
        raise HTTPException(404, "Nobody here by that name")
    return Response(who.page_css, media_type="text/css", headers={"Cache-Control": "public, max-age=31536000, immutable"})


@router.post("/settings/view", dependencies=FORM)
def save_view(request: Request, rating: str = Form("safe"), adult: bool = Form(False), hidden_tags: str = Form(""),
              user: User = Depends(require_user), db: Session = Depends(get_db)):
    accounts.choose_what_to_see(db, user, rating, adult, hidden_tags)
    flash(request, "Saved.")
    return back_to("/settings")


@router.post("/settings/api-key", dependencies=FORM)
def api_key(request: Request, action: str = Form("make"), user: User = Depends(require_user), db: Session = Depends(get_db)):
    from .api_routes import make_key
    if action == "remove":
        user.api_key_hash = None
        db.commit()
        flash(request, "The key is gone. Apps using it see only what visitors see.")
    else:
        flash(request, f"Your new API key is {make_key(db, user)} . Copy it into your app now: it won't be shown again.")
    return back_to("/settings#apps")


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
    from .. import needs
    return render(request, "reports.html", user, needs=needs.of(db, user))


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


# The settings on each tab of the admin page, by section of sitesettings
SETTINGS_TABS = {"general": ("emergency", "site", "pages"), "joining": ("joining", "newcomers", "addresses"),
                 "uploads": ("uploads",), "spam": ("filters", "limits"), "servers": ()}


def settings_tab(section: str) -> str:
    """Where a section of the settings is."""
    tab = next((t for t, sections in SETTINGS_TABS.items() if section in sections), "general")
    return ("/admin" if tab == "general" else f"/admin/{tab}") + f"#{section}"


@router.get("/admin")
@router.get("/admin/joining")
@router.get("/admin/uploads")
@router.get("/admin/spam")
@router.get("/admin/servers")
def admin_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    from ..posts import used
    tab = request.url.path.rstrip("/").removeprefix("/admin").lstrip("/") or "general"
    title = {"general": "General", "joining": "Signing up", "uploads": "Uploads", "spam": "Spam", "servers": "Servers"}[tab]
    return render(request, "admin.html", user, tab=tab, title=title, blocked=db.scalars(select(BlockedServer).order_by(BlockedServer.domain)).all(),
                  total=db.scalar(select(func.count()).select_from(User).where(User.local, User.is_bot.is_(False), User.deleted.is_(False))),
                  used=used(db), forbidden=sorted(tags.forbidden()), saved=sitesettings.saved(db),
                  sections={key: sitesettings.SECTIONS[key] for key in SETTINGS_TABS[tab]},
                  missing=[t for t in tags.DEFAULT_FORBIDDEN if t not in tags.forbidden()])


@router.post("/admin/settings/{section}", dependencies=FORM)
async def admin_settings(request: Request, section: str, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    form = dict((await request.form()).items())

    def work() -> str:
        if form.get("action") == "reset":
            sitesettings.reset(db, user, section)
            return "Back to config.toml's settings."
        changed = sitesettings.save(db, user, section, form)
        return "Saved." if changed else "Nothing changed."
    flash(request, await run_in_threadpool(work))
    return back_to(settings_tab(section))


@router.get("/admin/cleanup")
def admin_cleanup_page(request: Request, who: str = "", user: User = Depends(require_admin), db: Session = Depends(get_db)):
    from .. import cleanup
    person = _person(db, who)
    from .. import addresses
    return render(request, "cleanup.html", user, who=person, booru=None, plan=cleanup.plan(db, user, person, None),
                  neighbours=addresses.neighbours(db, [person]).get(person.id, []))


@router.post("/admin/cleanup", dependencies=FORM)
def admin_cleanup(request: Request, who: str = "", reason: str = Form(""), ban_files: bool = Form(False),
                  stop_them: bool = Form(False), user: User = Depends(require_admin), db: Session = Depends(get_db)):
    from .. import cleanup
    person = _person(db, who)
    done = cleanup.carry_out(db, user, person, None, reason, ban_files, stop_them)
    flash(request, f"Cleaned up after {person.handle}." + (" There's more: run it again." if done.more else ""))
    return back_to("/admin/people")


@router.get("/invites")
def invites_page(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    from .. import invites
    mine = invites.of(db, user, everyone=user.is_admin)
    return render(request, "invites.html", user, invites=mine, may=invites.may_invite(user),
                  joined=invites.joined(db, [i.id for i in mine]), usable=invites.usable)


@router.post("/invites", dependencies=FORM)
def invites_act(request: Request, uses: int = Form(1), days: int = Form(7), revoke: int = Form(0),
                user: User = Depends(require_user), db: Session = Depends(get_db)):
    from .. import invites
    from ..models import Invite
    if revoke:
        invite = db.get(Invite, revoke)
        if invite is None:
            raise ServiceError("There's no such invite.", 404)
        invites.revoke(db, user, invite)
        flash(request, "Taken back. The link no longer works.")
    else:
        invite = invites.make(db, user, uses, days)
        flash(request, "Here's a new invite link. Copy it from the list below and send it to whoever it's for.")
    return back_to("/invites")


@router.get("/admin/banned-files")
def admin_banned_files(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    from .. import bans
    return render(request, "banned_files.html", user, booru=None, rows=bans.listed(db, None))


@router.post("/admin/banned-files", dependencies=FORM)
def admin_ban_file(request: Request, picture: UploadFile | None = File(None), sha256: str = Form(""), reason: str = Form(""),
                   lift: int = Form(0), user: User = Depends(require_admin), db: Session = Depends(get_db)):
    from .routes import ban_or_lift
    flash(request, ban_or_lift(db, user, None, picture, sha256, reason, lift))
    return back_to("/admin/banned-files")


@router.get("/admin/notes")
def admin_notes(request: Request, who: str = "", user: User = Depends(require_admin), db: Session = Depends(get_db)):
    from .. import notes
    person = _person(db, who)
    return render(request, "notes.html", user, booru=None, who=person, rows=notes.about(db, user, None, person))


@router.post("/admin/notes", dependencies=FORM)
def admin_note(request: Request, who: str = "", text: str = Form(""), drop: int = Form(0), user: User = Depends(require_admin),
               db: Session = Depends(get_db)):
    from .routes import note_or_drop
    person = _person(db, who)
    note_or_drop(db, user, None, person, text, drop)
    return back_to(f"/admin/notes?who={quote(person.username + '@' + person.domain)}")


@router.get("/admin/networks")
def admin_networks(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    from .. import addresses
    from ..models import utcnow
    addresses.forget_old(db)
    return render(request, "networks.html", user, rows=addresses.blocked(db), keeping=addresses.keeping(), now=utcnow())


@router.post("/admin/networks", dependencies=FORM)
def admin_networks_act(request: Request, network: str = Form(""), action: str = Form(""), note: str = Form(""), days: int = Form(0),
                       user: User = Depends(require_admin), db: Session = Depends(get_db)):
    from .. import addresses
    if action == "unblock":
        addresses.unblock(db, user, network)
        flash(request, "Lifted. That network can sign up again.")
    else:
        row = addresses.block(db, user, network, note, days)
        flash(request, f"Nobody can sign up from {row.network} now, except with an invite.")
    return back_to("/admin/networks")


@router.get("/admin/people")
def admin_people(request: Request, where: str = "here", network: str = "", q: str = "", show: str = "", sort: str = "new",
                 page: int = 1, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    """Everyone with an account, with how much each has done here. `network`: only those whose kept addresses are in it."""
    from .. import addresses, notes, people
    from ..models import Invite
    addresses.forget_old(db)
    here = where != "elsewhere" or bool(network)
    page, sort, show = min(max(page, 1), 100_000), sort if sort in people.SORTS else "new", show if show in people.SHOWS else ""
    only = None
    if network:
        net = addresses.network(network.split("/")[0])
        only = [p.id for p in addresses.on_network(db, net)] if net else []
    rows, total = people.listed(db, here, q, show, sort, page, only)
    them = [r.user for r in rows]
    inviters = {i.id: i.user for i in db.scalars(select(Invite).where(Invite.id.in_({p.invite_id for p in them if p.invite_id})))}
    return render(request, "people.html", user, rows=rows, total=total, page=page, size=people.SIZE, q=q, show=show, sort=sort,
                  shows=people.SHOWS, sorts=people.SORTS,
                  filters={"where": "" if here else "elsewhere", "network": network, "q": q, "show": show, "sort": "" if sort == "new" else sort},
                  made_here=here, inviters=inviters, network=addresses.network(network.split("/")[0]) if network else "",
                  nets={p.id: addresses.networks_of(p) for p in them},
                  neighbours=addresses.neighbours(db, them) if here else {}, keeping=addresses.keeping(),
                  note_counts=notes.counts(db, None, [p.id for p in them]),
                  blocked_nets={p.id: any(addresses.is_blocked(db, a) for a in (p.signup_address, p.last_address) if a) for p in them})


@router.post("/admin/people", dependencies=FORM)
def admin_people_act(request: Request, action: str = Form(""), who: list[str] = Form([]), reason: str = Form(""),
                     confirmed: bool = Form(False), days: int = Form(0), back: str = Form("/admin/people"), user: User = Depends(require_admin), db: Session = Depends(get_db)):
    from .. import cleanup
    people = [p for p in (accounts.find_handle(db, w) for w in dict.fromkeys(who[:200])) if p is not None and not p.deleted]
    if not people:
        flash(request, "Nobody was ticked.")
        return back_to(back)
    if action in ("suspend", "restore"):
        done = 0
        for person in people:
            if person.id != user.id and not (person.local and person.is_admin) and (action == "suspend" or person.suspended):
                accounts.suspend(db, user, person, action == "suspend", days)
                done += 1
        flash(request, f"{'Suspended' if action == 'suspend' else 'Lifted the suspension of'} {many(done, 'account', 'accounts')}.")
        return back_to(back)
    if action == "block_networks":
        from .. import addresses
        nets = {n for p in people if not (p.local and p.is_admin) for n in addresses.networks_of(p)}
        for net in nets:
            addresses.block(db, user, net, note=f"from the newest accounts list: {', '.join(p.handle for p in people)}"[:300])
        flash(request, f"Stopped sign-ups from {many(len(nets), 'network', 'networks')}." if nets
              else "No addresses are kept for those accounts.")
        return back_to("/admin/networks" if nets else "/admin/people")
    if action != "cleanup":
        raise ServiceError("Choose what to do.")
    people = [p for p in people if p.id != user.id and not (p.local and p.is_admin)]
    if not confirmed:                                  # show what would go, all together, first
        plans = [cleanup.plan(db, user, p, None) for p in people]
        return render(request, "cleanup_many.html", user, plans=plans)
    for person in people:
        cleanup.carry_out(db, user, person, None, reason, stop_them=True)
    flash(request, f"Cleaned up after {many(len(people), 'account', 'accounts')}, and suspended them.")
    return back_to("/admin/people")


def _person(db: Session, who: str) -> User:
    person = accounts.find_handle(db, who) if who else None
    if person is None or person.deleted:
        raise ServiceError("This server doesn't know anyone by that name.", 404)
    return person


@router.post("/admin/rating", dependencies=FORM)
def admin_rating(request: Request, rating: str = Form(""), user: User = Depends(require_admin), db: Session = Depends(get_db)):
    lowered = boorus.set_server_rating(db, user, rating)
    flash(request, f"Posts here can now be rated up to {rating}."
          + (f" {lowered} {'booru that allowed more was' if lowered == 1 else 'boorus that allowed more were'} brought down to it." if lowered else ""))
    return back_to("/admin/uploads#rating")


@router.post("/admin/forbidden", dependencies=FORM)
def admin_forbidden(request: Request, forbidden: str = Form(""), defaults: bool = Form(False), user: User = Depends(require_admin),
                    db: Session = Depends(get_db)):
    from ..tags import DEFAULT_FORBIDDEN
    added, removed = boorus.set_forbidden_tags(db, user, " ".join(DEFAULT_FORBIDDEN) if defaults else forbidden)
    said = [f"Added {', '.join(added)}." if added else "", f"Took off {', '.join(removed)}." if removed else ""]
    flash(request, " ".join(s for s in said if s) or "Nothing changed.")
    return back_to("/admin/uploads#forbidden")


@router.post("/admin/person", dependencies=FORM)
def admin_person(request: Request, who: str = Form(""), action: str = Form(""), days: int = Form(0),
                 back: str = Form("/admin/people"), user: User = Depends(require_admin), db: Session = Depends(get_db)):
    person = accounts.find_handle(db, who)
    if person is None or person.deleted:
        raise ServiceError("This server doesn't know anyone by that name.", 404)
    if action == "cleanup":
        return back_to(f"/admin/cleanup?who={quote(person.username + '@' + person.domain)}")
    if action == "password":
        accounts.check_resettable(user, person)
        return back_to(f"/admin/password?who={person.username}")
    if action in ("suspend", "restore"):
        accounts.suspend(db, user, person, action == "suspend", days)
    elif action == "admin" and person.local:
        person.is_admin = True
        boorus.log(db, None, user, f"made {person.handle} an admin")
        db.commit()
    flash(request, "Done.")
    return back_to(back)


@router.get("/admin/password")
def reset_password_page(request: Request, who: str = "", user: User = Depends(require_admin), db: Session = Depends(get_db)):
    person = _person(db, who)
    accounts.check_resettable(user, person)
    return render(request, "reset_password.html", user, who=person)


@router.post("/admin/password", dependencies=FORM)
def reset_password(request: Request, who: str = Form(""), user: User = Depends(require_admin), db: Session = Depends(get_db)):
    person = _person(db, who)
    password = accounts.reset_password(db, user, person)
    response = render(request, "reset_password.html", user, who=person, password=password)     # only here: never kept or sent on
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/admin/server", dependencies=FORM)
def admin_server(request: Request, domain: str = Form(""), action: str = Form("block"), user: User = Depends(require_admin),
                 db: Session = Depends(get_db)):
    domain = domain.strip().lower()
    row = db.get(BlockedServer, domain)
    theirs = [b for b in db.scalars(select(Booru).where(Booru.local.is_(False)))
              if b.domain.split(":")[0] == domain or b.domain.split(":")[0].endswith(f".{domain}")]
    if action in ("block", "limit"):
        if not DOMAIN_RE.fullmatch(domain) or domain == settings.domain:
            raise ServiceError("Give the server's name, like example.com.")
        if row is not None and row.level == action:
            flash(request, "It already was.")
            return back_to("/admin/servers")
        if row is None:
            row = BlockedServer(domain=domain, level=action)
            db.add(row)
        was, row.level = row.level, action
        for booru in theirs:
            if action == "block":
                booru.deleted = True            # out of sight. Its details are fetched again if it's unblocked
            booru.fetched_at = None
        boorus.log(db, None, user, f"{'blocked' if action == 'block' else 'limited'} the server {domain}")
    elif row is not None:
        db.delete(row)
        for booru in theirs:
            booru.fetched_at = None
        boorus.log(db, None, user, f"{'unblocked' if row.level == 'block' else 'stopped limiting'} the server {domain}")
    db.commit()
    flash(request, "Done.")
    return back_to("/admin/servers")


@router.get("/log")
def log_page(request: Request, user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(LogEntry).order_by(LogEntry.id.desc()).limit(200)).all()
    return render(request, "log.html", user, rows=rows)
