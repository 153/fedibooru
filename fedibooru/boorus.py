"""Boorus: starting one, its settings, who may do what there, and following."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import files, urls
from .accounts import check_name_free
from .config import RATINGS, settings
from .errors import ServiceError
from .models import Booru, Comment, Follow, KeyValue, LogEntry, Post, Role, User, utcnow
from .security import generate_keypair, valid_name
from .subdomains import RESERVED
from .text import clean_line, clean_text

PROTOCOL = 1
UPLOAD_POLICIES = {"anyone": "Anyone with an account", "review": "Anyone, but newcomers' first posts wait for approval",
                   "approved": "Only people the moderators approve"}
COMMENT_POLICIES = {"anyone": "Anyone, from any Fediverse software", "boorus": "Only people on Fedibooru servers",
                    "nobody": "Nobody"}
ACCENTS = ("red", "orange", "gold", "green", "teal", "blue", "violet", "pink", "grey")
ROLES = {"moderator": "Moderator", "approved": "Approved", "banned": "Banned"}
MOST_PER_PAGE = 500


def log(db: Session, booru: Booru | None, user: User | None, action: str) -> None:
    db.add(LogEntry(booru_id=booru.id if booru else None, user_id=user.id if user else None, action=action[:500]))


def find(db: Session, handle: str) -> Booru | None:
    """One this server knows, by name or name@server."""
    name, _, domain = handle.strip().lower().lstrip("!").partition("@")
    return db.scalar(select(Booru).where(Booru.name == name, Booru.domain == (domain or settings.domain)))


def create(db: Session, user: User, name: str, title: str, description: str = "", upload_policy: str = "review",
           max_rating: str = "safe") -> Booru:
    name = name.strip().lower().replace(" ", "_").replace("-", "_")
    if user.suspended or user.deleted:
        raise ServiceError("This account is suspended.", 403)
    if settings.read_only and not user.is_admin:
        raise ServiceError(read_only_message(), 503)
    if settings.booru_creation == "admins" and not user.is_admin:
        raise ServiceError("Only admins can start boorus on this server.", 403)
    if not valid_name(name):
        raise ServiceError("A booru's name is 2 to 32 characters: a-z, 0-9 and _.")
    if name in RESERVED:
        raise ServiceError(f"No booru can use the name {name}, because it could be mistaken for the server itself. Pick another one.")
    from .filters import refuse
    refuse(db, user, None, name.replace("_", " "), title, description, queue=False)
    check_name_free(db, name)
    recent = db.scalar(select(func.count()).select_from(LogEntry).join(Booru, LogEntry.booru_id == Booru.id).where(
        LogEntry.user_id == user.id, LogEntry.action == STARTED, LogEntry.created_at > utcnow() - timedelta(days=1))) or 0
    if recent >= settings.boorus_per_day and not user.is_admin:
        raise ServiceError("You've started several boorus today. Try again tomorrow.", 429)
    private, public = generate_keypair()
    ap_id, ap = urls.booru(name), f"{urls.base()}/ap/b/{name}"
    booru = Booru(name=name, domain=settings.domain, local=True, ap_id=ap_id, url=ap_id, inbox=f"{ap}/inbox",
                  shared_inbox=urls.shared_inbox(), followers_url=f"{ap}/followers", posts_url=f"{ap}/posts",
                  private_key_pem=private, public_key_pem=public, title=clean_line(title, 100) or name)
    _set(booru, description=description, upload_policy=upload_policy, max_rating=max_rating)
    db.add(booru)
    db.flush()
    db.add_all([Role(user_id=user.id, booru_id=booru.id, role="moderator"),
                Follow(user_id=user.id, booru_id=booru.id, accepted=True)])
    log(db, booru, user, STARTED)
    db.commit()
    return booru


STARTED = "started the booru"


def _set(booru: Booru, **values) -> None:
    for key, allowed in {"upload_policy": UPLOAD_POLICIES, "comment_policy": COMMENT_POLICIES, "max_rating": RATINGS,
                         "accent": ("", *ACCENTS)}.items():
        if key in values and values[key] not in allowed:
            raise ServiceError("That isn't one of the choices.")
    if "max_rating" in values and RATINGS.index(values["max_rating"]) > RATINGS.index(settings.max_rating):
        raise ServiceError(f"This server only allows posts rated up to “{settings.max_rating}”.")
    if "posts_per_page" in values:
        wanted = str(values["posts_per_page"] or "").strip()
        if wanted and not (wanted.isdigit() and 1 <= int(wanted) <= MOST_PER_PAGE):
            raise ServiceError(f"Posts on a page: give a number from 1 to {MOST_PER_PAGE}, or leave it empty for the server's.")
        values["posts_per_page"] = int(wanted) if wanted else None
    if "title" in values:
        values["title"] = clean_line(values["title"], 100) or booru.name
    for key, most in {"description": 500, "rules": 5000}.items():
        if key in values:
            values[key] = clean_text(values[key], most)
    for key, value in values.items():
        setattr(booru, key, value)


def update(db: Session, user: User, booru: Booru, logo: bytes | None = None, drop_logo: bool = False, **values) -> None:
    from .ap import outbound
    must_moderate(db, user, booru)
    _set(booru, **values)
    if logo:
        booru.logo = files.save_logo(logo)
    elif drop_logo:
        booru.logo = None
    log(db, booru, user, "changed the settings")
    outbound.announce_booru(db, booru)
    db.commit()
    outbound.wake()


SWITCHES = {"uploads_paused": "pause uploads and tag changes", "comments_paused": "pause comments",
            "hold_all": "hold everything for review"}


def set_switches(db: Session, user: User, booru: Booru, notice: str, blocked_words: str | None = None, **switches: bool) -> list[str]:
    """The booru's emergency switches. Returns what changed, as words for the log."""
    must_moderate(db, user, booru)
    changed = [("turned on: " if on else "turned off: ") + SWITCHES[key] for key, on in switches.items()
               if key in SWITCHES and bool(on) != getattr(booru, key)]
    notice = clean_line(notice, 300)
    if notice != booru.notice:
        changed.append(f"set the notice to “{notice}”" if notice else "took the notice down")
    if blocked_words is not None:
        from .filters import entries
        words = "\n".join(dict.fromkeys(entries(clean_text(blocked_words, 20_000))))
        old, new = set(entries(booru.blocked_words)), set(entries(words))
        if old != new:
            changed.append(f"blocked words: {len(new - old)} added, {len(old - new)} taken off")
        booru.blocked_words = words
    for key, on in switches.items():
        if key in SWITCHES:
            setattr(booru, key, bool(on))
    booru.notice = notice
    if changed:
        log(db, booru, user, "; ".join(changed))
    db.commit()
    return changed


def server_blocked(booru: Booru, user: User | None) -> bool:
    """Whether the booru blocks the server they're on."""
    if user is None or user.local or not booru.blocked_servers:
        return False
    host = user.domain.lower().split(":")[0]
    return any(host == d or host.endswith("." + d) for d in booru.blocked_servers.split())


def set_moderation(db: Session, user: User, booru: Booru, min_width: int = 0, min_height: int = 0, min_tags: int = 0,
                   need_source: bool = False, flags_to_hide: int = 0, blocked_servers: str = "", turn_down_reasons: str | None = None) -> list[str]:
    """Quality rules for uploads, hiding flagged posts, and servers the booru blocks. Returns what changed."""
    must_moderate(db, user, booru)
    for label, value, most in (("Narrowest", min_width, 20_000), ("Shortest", min_height, 20_000), ("Fewest tags", min_tags, 100),
                               ("Flags", flags_to_hide, 1000)):
        if not 0 <= value <= most:
            raise ServiceError(f"{label}: give a number from 0 to {most:,}.")
    servers = []
    for word in re.split(r"[\s,]+", blocked_servers.lower()):
        word = word.strip().removeprefix("https://").removeprefix("http://").strip("/").lstrip("@")
        word = word.rsplit("@", 1)[-1]
        if not word:
            continue
        if not re.fullmatch(r"[a-z0-9.-]+\.[a-z0-9-]+(:\d+)?", word) or word.split(":")[0] == settings.domain:
            raise ServiceError(f"“{word}” isn't another server's name, like example.com.")
        servers.append(word.split(":")[0])
    servers = list(dict.fromkeys(servers))[:500]
    from .notices import clean_reasons
    new = dict(min_width=min_width, min_height=min_height, min_tags=min_tags, need_source=bool(need_source),
               flags_to_hide=flags_to_hide, blocked_servers="\n".join(servers),
               turn_down_reasons=booru.turn_down_reasons if turn_down_reasons is None else clean_reasons(turn_down_reasons))
    words = {"min_width": "narrowest upload", "min_height": "shortest upload", "min_tags": "fewest tags",
             "need_source": "a source needed", "flags_to_hide": "flags that hide a post"}
    changed = [f"{words[k]}: {getattr(booru, k)} → {v}" for k, v in new.items() if k in words and getattr(booru, k) != v]
    old_servers = set(booru.blocked_servers.split())
    if set(servers) != old_servers:
        added, gone = sorted(set(servers) - old_servers), sorted(old_servers - set(servers))
        changed += [f"blocked {s}" for s in added] + [f"unblocked {s}" for s in gone]
    if new["turn_down_reasons"] != booru.turn_down_reasons:
        changed.append("reasons for turning down changed")
    for k, v in new.items():
        setattr(booru, k, v)
    if changed:
        log(db, booru, user, "; ".join(changed))
    db.commit()
    return changed


def delete_booru(db: Session, user: User, booru: Booru) -> None:
    """The posts go too, and their files."""
    from . import posts
    from .ap import outbound
    must_moderate(db, user, booru)
    for post in db.scalars(select(Post).where(Post.booru_id == booru.id, Post.status != "removed")).all():
        posts.drop(db, post, "The booru was deleted.")
    booru.deleted, booru.logo = True, None
    outbound.announce_booru(db, booru)
    log(db, None, user, f"deleted the booru !{booru.name}")
    db.commit()
    posts.clean_files(db)
    outbound.wake()


# ---- who may do what -----------------------------------------------------------------------------------


def role(db: Session, booru: Booru, user: User | None) -> str | None:
    if user is None:
        return None
    row = db.scalar(select(Role).where(Role.booru_id == booru.id, Role.user_id == user.id))
    return None if row is None or row.over else row.role


def moderates(db: Session, user: User | None, booru: Booru) -> bool:
    return (user is not None and user.local and booru.local and not user.suspended and not user.deleted
            and (user.is_admin or role(db, booru, user) == "moderator"))


def must_moderate(db: Session, user: User, booru: Booru) -> None:
    if not moderates(db, user, booru):
        raise ServiceError("Only this booru's moderators can do that.", 403)


def is_new(user: User) -> bool:
    """An account made here in the last few hours (the admin page says how many). Admins never are."""
    hours = settings.new_account_hours
    return bool(hours) and user.local and not user.is_admin and user.created_at > utcnow() - timedelta(hours=hours)


def held_back(db: Session, user: User, booru: Booru) -> bool:
    """Whether everything from them waits for a moderator now, whatever they've done before, because a switch is on:
    the booru holds everything, or the server holds young accounts. Not for its moderators."""
    if moderates(db, user, booru):
        return False
    if booru.hold_all:
        return True
    if not user.local:
        from .ap.remote import is_limited
        if is_limited(db, user.domain):
            return True
    days = settings.hold_new_days
    return bool(days) and not user.is_admin and user.created_at > utcnow() - timedelta(days=days)


LINK = re.compile(r"https?://|www\.|\b[a-z0-9-]+\.(?:com|net|org|ru|cn|xyz|top|io|info|biz|click|link|site|online|shop)\b", re.I)


def check_links(db: Session, user: User, booru: Booru | None, *texts: str, before: str = "") -> None:
    """New accounts can't post links, unless the admin page allows it. `before`: what the text was, so that changing a
    text that has links already is fine, as long as no more are added."""
    if settings.new_account_links or not is_new(user) or (booru is not None and moderates(db, user, booru)):
        return
    if sum(len(LINK.findall(t or "")) for t in texts) > len(LINK.findall(before or "")):
        left = user.created_at + timedelta(hours=settings.new_account_hours) - utcnow()
        raise ServiceError(f"New accounts can't post links yet. Try again in {max(1, round(left.total_seconds() / 3600))} "
                           f"hours, or leave the link out.", 403)


def read_only_message() -> str:
    return "This server is read-only for now." + (f" {settings.notice}" if settings.notice else "")


TRUST_WINDOW = 10              # how many of someone's latest uploads their standing looks at


@dataclass
class Standing:
    """Whether someone's uploads to a booru here are shown at once, and if not, what would change that."""
    trusted: bool
    held_back: bool = False        # everything of theirs waits for now, whatever they've done
    lost: bool = False             # they were trusted, or would be, but for what was removed
    approved: int = 0              # of theirs that are up here
    recent: int = 0                # how many of their latest uploads have been decided, up to TRUST_WINDOW
    removed: int = 0               # how many of those a moderator removed
    more: int = 0                  # approved posts still needed
    waiting: int = 0
    most: int = 0                  # that may wait at once; 0: no limit

    @property
    def full(self) -> bool:
        return not self.trusted and bool(self.most) and self.waiting >= self.most


def standing(db: Session, user: User, booru: Booru) -> Standing:
    """Trust grows with approved uploads and goes with removed ones, in each booru by itself. It's only looked at where
    newcomers' posts wait. Moderators can trust someone for good by approving them in the booru's settings."""
    back = held_back(db, user, booru)
    if not back and (booru.upload_policy == "anyone" or moderates(db, user, booru) or role(db, booru, user) in ("moderator", "approved")):
        return Standing(trusted=True)
    theirs = (Post.booru_id == booru.id, Post.uploader_id == user.id)
    counts = dict(db.execute(select(Post.status, func.count()).where(*theirs, Post.status.in_(("live", "held"))).group_by(Post.status)).all())
    approved, waiting = counts.get("live", 0), counts.get("held", 0)
    latest = list(db.scalars(select(Post.taken_down).where(*theirs, (Post.status == "live") | Post.taken_down)
                             .order_by(Post.id.desc()).limit(TRUST_WINDOW)))         # the newest first
    few, limit = max(settings.newcomer_uploads - approved, 0), settings.trust_removals
    after = 0                      # approved posts until few enough of the latest are removed ones
    while limit and sum(latest[:TRUST_WINDOW - after]) >= limit:
        after += 1
    removed, more = sum(latest), max(few, after)
    most = max(settings.newcomer_waiting + (len(latest) - removed) - removed, 1) if settings.newcomer_waiting else 0
    return Standing(trusted=not back and not more, held_back=back, lost=after > 0, approved=approved, recent=len(latest),
                    removed=removed, more=more, waiting=waiting, most=most)


def known(db: Session, user: User, booru: Booru) -> bool:
    """Whether their uploads needn't wait for a moderator."""
    return standing(db, user, booru).trusted


def check_room(db: Session, user: User, booru: Booru) -> None:
    """Nobody can fill the review queue by themself."""
    now = standing(db, user, booru)
    if now.full:
        raise ServiceError(f"You have {now.waiting} post{'' if now.waiting == 1 else 's'} waiting for a moderator here, which is as many as you can "
                           "have for now. Try again when some have been looked at.", 429)


def heard(db: Session, user: User, booru: Booru) -> bool:
    """Whether their comments needn't wait: once one of theirs, or a post, has been approved."""
    if held_back(db, user, booru):
        return False
    return known(db, user, booru) or bool(
        db.scalar(select(Post.id).where(Post.booru_id == booru.id, Post.uploader_id == user.id, Post.status == "live").limit(1))
        or db.scalar(select(Comment.id).join(Post, Comment.post_id == Post.id).where(
            Post.booru_id == booru.id, Comment.author_id == user.id, Comment.status == "shown").limit(1)))


def may_take_part(db: Session, user: User, booru: Booru) -> None:
    if booru.deleted:
        raise ServiceError("This booru has been deleted.", 410)
    if user.suspended or user.deleted:
        raise ServiceError("This account is suspended.", 403)
    if server_blocked(booru, user):
        raise ServiceError("This booru doesn't take part with people from your server.", 403)
    if role(db, booru, user) == "banned":
        until = db.scalar(select(Role.until).where(Role.booru_id == booru.id, Role.user_id == user.id))
        raise ServiceError("This account is banned from this booru" + (f" until {until:%Y-%m-%d %H:%M} UTC." if until else "."), 403)
    if settings.read_only and not user.is_admin and not moderates(db, user, booru):
        raise ServiceError(read_only_message(), 503)


def may_upload(db: Session, user: User, booru: Booru) -> None:
    """Uploading and changing tags. For a booru elsewhere, its own server decides."""
    may_take_part(db, user, booru)
    if booru.local and booru.upload_policy == "approved" and not moderates(db, user, booru) \
            and role(db, booru, user) not in ("moderator", "approved"):
        raise ServiceError("Only people the moderators have approved can add to this booru.", 403)
    if booru.local and booru.uploads_paused and not moderates(db, user, booru):
        raise ServiceError("Uploads and tag changes are paused in this booru for now." + (f" {booru.notice}" if booru.notice else ""), 503)


def set_role(db: Session, user: User, booru: Booru, who: User, new: str, days: int = 0) -> None:
    """`days`: for a ban, how long, if it should end by itself; 0: until a moderator lifts it."""
    must_moderate(db, user, booru)
    if new and new not in ROLES:
        raise ServiceError("That isn't one of the choices.")
    if not 0 <= days <= 3650:
        raise ServiceError("Give a number of days up to 3,650, or 0 for no end.")
    days = days if new == "banned" else 0
    if new == "moderator" and not who.local:
        raise ServiceError("A moderator needs an account on this server.")
    row = db.scalar(select(Role).where(Role.booru_id == booru.id, Role.user_id == who.id))
    if row is not None and row.role == "moderator" and new != "moderator":
        others = db.scalar(select(Role.id).where(Role.booru_id == booru.id, Role.role == "moderator", Role.user_id != who.id))
        if others is None:
            raise ServiceError("A booru needs a moderator. Add another one first.")
    until = utcnow() + timedelta(days=days) if days else None
    if row is None and new:
        db.add(Role(booru_id=booru.id, user_id=who.id, role=new, until=until))
    elif row is not None and new:
        row.role, row.until = new, until
    elif row is not None:
        db.delete(row)
    log(db, booru, user, (f"made {who.handle} {ROLES[new].lower()}" + (f" for {days} day{'s' if days != 1 else ''}" if days else ""))
        if new else f"took away {who.handle}'s role")
    db.commit()


def people(db: Session, booru: Booru) -> list[Role]:
    order = list(ROLES)
    return sorted((r for r in db.scalars(select(Role).where(Role.booru_id == booru.id)) if not r.over),
                  key=lambda r: (order.index(r.role), r.user.username))


# ---- following ------------------------------------------------------------------------------------------


def following(db: Session, user: User | None, booru: Booru) -> Follow | None:
    return None if user is None else db.scalar(select(Follow).where(Follow.user_id == user.id, Follow.booru_id == booru.id))


def follow(db: Session, user: User, booru: Booru) -> None:
    from .ap import outbound
    if booru.deleted or following(db, user, booru):
        return
    activity_id = None if booru.local else urls.new_activity("follow")
    db.add(Follow(user_id=user.id, booru_id=booru.id, accepted=booru.local, activity_id=activity_id))
    if not booru.local:
        outbound.send_follow(db, user, booru, activity_id)
        if booru.backfill_page is None:
            booru.backfill_page = 1
    db.commit()
    outbound.wake()


def unfollow(db: Session, user: User, booru: Booru) -> None:
    from .ap import outbound
    row = following(db, user, booru)
    if row is None:
        return
    if not booru.local:
        outbound.send_follow(db, user, booru, row.activity_id, undo=True)
    db.delete(row)
    db.commit()
    outbound.wake()


def followed(db: Session, user: User | None) -> list[Booru]:
    if user is None:
        return []
    return list(db.scalars(select(Booru).join(Follow, Follow.booru_id == Booru.id)
                           .where(Follow.user_id == user.id, Booru.deleted.is_(False)).order_by(Booru.title)))


def directory(db: Session, local: bool) -> list[Booru]:
    found = db.scalars(select(Booru).where(Booru.local.is_(local), Booru.deleted.is_(False), Booru.listed)
                       .order_by(Booru.post_count.desc(), Booru.name).limit(200))
    if local:
        return list(found)
    from .ap.remote import is_limited
    return [b for b in found if not is_limited(db, b.domain)]


# ---- the post counter on a booru's front page ---------------------------------------------------------------


def digits(db: Session, booru: Booru) -> list[str] | None:
    """The names of the pictures for 0 to 9, if the booru has a set of its own."""
    row = db.get(KeyValue, f"counter:{booru.id}") if booru.local else None
    return json.loads(row.value) if row else None


CSS_MOST = 50_000
# A booru's CSS may change how its pages look, but not make visitors' browsers fetch anything: that would tell another
# server who visits, and selectors can read what's in a page's forms out a picture at a time. So no url(), image-set()
# or @import, and no backslashes, which could spell them another way.
CSS_REFUSED = re.compile(r"url\(|image-set\(|image\(|cross-fade\(|src\(|@import|@namespace|\\|</", re.I)


def set_css(db: Session, user: User, booru: Booru, text: str) -> None:
    must_moderate(db, user, booru)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", (text or "").replace("\r\n", "\n")).strip()
    if len(text) > CSS_MOST:
        raise ServiceError(f"That's more than {CSS_MOST:,} characters of CSS.")
    if bad := CSS_REFUSED.search(text):
        line = text.count("\n", 0, bad.start()) + 1
        raise ServiceError(f"Line {line} has “{bad.group(0)}”. A booru's CSS can't load anything from elsewhere, "
                           "nor use backslashes: pictures go in the logo and counter settings.")
    if text == booru.css:
        return
    booru.css = text
    log(db, booru, user, "changed the CSS" if text else "took away the CSS")
    db.commit()


def set_digits(db: Session, user: User, booru: Booru, uploads: list[tuple[str, bytes]]) -> None:
    """Ten pictures, each with its digit in its file name, as in 0.gif or digit_7.png."""
    must_moderate(db, user, booru)
    found: dict[int, bytes] = {}
    for filename, data in uploads:
        number = re.sub(r"\D", "", filename.rsplit(".", 1)[0])
        if len(number) != 1:
            raise ServiceError(f"“{filename}” should be named after its digit, as in 7.gif.")
        if int(number) in found:
            raise ServiceError(f"There are two pictures for {number}.")
        found[int(number)] = data
    if missing := [str(n) for n in range(10) if n not in found]:
        raise ServiceError(f"Choose all ten digits at once. {', '.join(missing)} {'is' if len(missing) == 1 else 'are'} missing.")
    names = [files.save_digit(found[n]) for n in range(10)]
    row = db.get(KeyValue, f"counter:{booru.id}")
    if row:
        row.value = json.dumps(names)
    else:
        db.add(KeyValue(key=f"counter:{booru.id}", value=json.dumps(names)))
    db.commit()


def drop_digits(db: Session, user: User, booru: Booru) -> None:
    must_moderate(db, user, booru)
    if row := db.get(KeyValue, f"counter:{booru.id}"):
        db.delete(row)
        db.commit()


# ---- the server's highest rating -----------------------------------------------------------------------------


def load_admin_settings(db: Session) -> None:
    """What admins chose on the admin page, saved in the database, wins over config.toml."""
    row = db.get(KeyValue, "max_rating")
    if row and row.value in RATINGS:
        settings.max_rating = row.value
    if row := db.get(KeyValue, "forbidden_tags"):
        settings.forbidden_tags = row.value
    from . import sitesettings
    sitesettings.load(db)


def _save(db: Session, key: str, value: str) -> None:
    row = db.get(KeyValue, key)
    if row:
        row.value = value
    else:
        db.add(KeyValue(key=key, value=value))


def set_server_rating(db: Session, user: User, rating: str) -> int:
    """Change the highest rating any booru here can allow. Boorus that allowed more are brought down to it.
    Returns how many were."""
    if not user.is_admin:
        raise ServiceError("Only admins can do that.", 403)
    if rating not in RATINGS:
        raise ServiceError("Choose safe, questionable or explicit.")
    if rating == settings.max_rating:
        return 0
    lowered = 0
    above = [r for r in RATINGS if RATINGS.index(r) > RATINGS.index(rating)]
    for booru in db.scalars(select(Booru).where(Booru.local, Booru.max_rating.in_(above))):
        booru.max_rating = rating
        lowered += 1
    _save(db, "max_rating", rating)
    log(db, None, user, f"set the highest rating on this server to {rating}, from {settings.max_rating}")
    db.commit()
    settings.max_rating = rating
    return lowered


def set_forbidden_tags(db: Session, user: User, text: str) -> tuple[list[str], list[str]]:
    """Change the tags nobody here can use. Returns those added and those taken off."""
    from . import tags
    if not user.is_admin:
        raise ServiceError("Only admins can do that.", 403)
    wanted = sorted({tags.clean_name(t) for t in re.split(r"[\s,]+", text or "")} - {""})
    if len(wanted) > 1000:
        raise ServiceError("That's more than 1,000 tags.")
    before = tags.forbidden()
    added, removed = [t for t in wanted if t not in before], sorted(before - set(wanted))
    if not (added or removed):
        return [], []
    _save(db, "forbidden_tags", " ".join(wanted))
    said = "; ".join(part for part in (added and "added " + ", ".join(added), removed and "took off " + ", ".join(removed)) if part)
    log(db, None, user, f"changed the forbidden tags: {said}")
    db.commit()
    settings.forbidden_tags = " ".join(wanted)
    return added, removed
