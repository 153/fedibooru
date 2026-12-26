"""The server's settings that admins can change on the admin page, without a restart.

config.toml gives the starting values. A value saved on the admin page is kept in the database and wins over the file,
until an admin puts the file's values back. The rating and forbidden tags have their own sections of the admin page,
in boorus.py; they're saved the same way.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from . import ratelimit
from .config import DEFAULTS, _parse, settings
from .errors import ServiceError
from .models import KeyValue, User
from .text import clean_line, clean_text


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    hint: str = ""
    low: int = 0
    high: int = 0
    choices: tuple[tuple[str, str], ...] = ()
    long: bool = False                       # a list, one a line

    @property
    def kind(self) -> str:
        default = DEFAULTS[self.key]
        return "choice" if self.choices else "lines" if self.long else "bool" if isinstance(default, bool) else "number" if isinstance(default, int) else "text"


SECTIONS: dict[str, tuple[str, str, list[Field]]] = {
    "emergency": ("Emergency", "For a flood of spam. Each change takes effect at once and goes in the moderation log.", [
        Field("open_signups", "Anyone can make an account", "Untick to close sign-ups."),
        Field("read_only", "Read-only", "Only moderators and admins can upload, comment, tag, vote or start boorus. "
                                         "Reports still work."),
        Field("hold_new_days", "Hold everything from accounts younger than this many days",
              "Their uploads and comments wait for a moderator on every booru, here and from other servers. 0: off.",
              low=0, high=3650),
        Field("federation_paused", "Pause federation", "Other servers are told to send again later, so nothing is lost. "
                                                       "Sending from here goes on."),
        Field("notice", "Notice", "Shown at the top of every page, to say what's going on. Empty: none."),
    ]),
    "site": ("The site", "", [
        Field("name", "Name", "Shown in the header, page titles and to other servers."),
        Field("contact", "Contact address", "For reports and takedown requests, shown on every page. An email address or a link."),
    ]),
    "joining": ("Joining", "", [
        Field("captcha", "Ask for the letters in a picture when someone makes an account"),
        Field("booru_creation", "Who can start a booru", choices=(("members", "Anyone with an account"), ("admins", "Only admins"))),
        Field("boorus_per_day", "Boorus one person can start in a day", low=0, high=1000),
        Field("invites_from_members", "People can invite others",
              "Admins can always make invite links, which work while sign-ups are closed. With this, anyone whose "
              "account is no longer new can make a few too."),
    ]),
    "uploads": ("Uploads", "", [
        Field("newcomer_uploads", "Approved uploads before someone's posts no longer wait",
              "In boorus where newcomers' first posts wait for a moderator.", low=0, high=1000),
        Field("trust_removals", "Removed uploads, of someone's last 10, before their posts wait again",
              "In the same boorus. Copies, and posts people remove themselves, don't count. 0: they never wait again.", low=0, high=10),
        Field("newcomer_waiting", "Posts someone can have waiting at once",
              "For people whose posts wait for a moderator, in each booru. Each approved post adds one and each removed one takes "
              "one away. 0: no limit.", low=0, high=1000),
        Field("upload_max_mb", "Largest file, in MB", low=1, high=2000),
        Field("person_storage_mb", "Space for one person's uploads, in MB", "0: no limit.", low=0, high=10_000_000),
        Field("booru_storage_mb", "Space for one booru, in MB", "0: no limit.", low=0, high=10_000_000),
        Field("max_tags", "Most tags on one post", low=1, high=2000),
    ]),
    "newcomers": ("New accounts", "Accounts made here count as new for their first hours. Moderators and admins don't.", [
        Field("new_account_hours", "Hours an account counts as new", "0: none do.", low=0, high=24 * 365),
        Field("new_limit_uploads", "Uploads by a new account in 10 minutes", "0: no limit besides the usual.", low=0, high=100_000),
        Field("new_limit_comments", "Comments by a new account in 10 minutes", "0: no limit besides the usual.", low=0, high=100_000),
        Field("new_limit_messages", "Direct messages by a new account in an hour", "0: no limit besides the usual.", low=0, high=100_000),
        Field("new_account_links", "New accounts may post links",
              "In comments, descriptions, wiki pages and profiles. Spam is mostly links. A post's source is always allowed."),
    ]),
    "filters": ("Words and links", "One a line, matched as whole words in any case; * stands for any letters, as in "
                "casino*. A server's name, like spam.example, matches links to it. Moderators and admins aren't held to "
                "these, and each booru can add its own blocked words.", [
        Field("blocked_words", "Blocked", "Refused in uploads, tags, descriptions, comments, wiki pages, profiles and "
              "booru names, from here and from other servers.", long=True),
        Field("held_words", "Held", "Uploads and comments with these wait for a moderator. Wiki pages and profiles "
              "with them are refused.", long=True),
    ]),
    "addresses": ("Addresses", "The network address someone signs up and last logged in from, to spot one person "
                  "making many accounts. Only admins see them; they're never in the public log. The about page says "
                  "they're kept, and for how long.", [
        Field("keep_addresses_days", "Days to keep them", "0: keep none, and forget those already kept.", low=0, high=365),
    ]),
    "pages": ("Pages", "", [
        Field("posts_per_page", "Posts on a page of search results", "Each booru can choose its own.", low=1, high=500),
        Field("comments_per_page", "Comments on a page of recent comments", low=1, high=500),
    ]),
    "limits": ("Limits", "How many times someone may do something before they have to wait. 0: no limit. Moderators "
               "aren't exempt. Lower them during a flood of spam.", [
        Field("limit_uploads", "Uploads by one person in 10 minutes", low=0, high=100_000),
        Field("limit_comments", "Comments by one person in 10 minutes", low=0, high=100_000),
        Field("limit_tag_changes", "Tag changes by one person in 10 minutes", low=0, high=100_000),
        Field("limit_wiki_edits", "Wiki edits by one person in an hour", low=0, high=100_000),
        Field("limit_votes", "Votes by one person in an hour", low=0, high=100_000),
        Field("limit_flags", "Flags by one person in an hour", low=0, high=100_000),
        Field("limit_messages", "Direct messages by one person in an hour", low=0, high=100_000),
        Field("limit_reports", "Reports from one address in an hour", "Reports don't need an account.", low=0, high=100_000),
        Field("limit_signups", "New accounts from one address in an hour", low=0, high=100_000),
    ]),
}
FIELDS = {f.key: f for _, _, fields in SECTIONS.values() for f in fields}

# What config.toml (or the environment) says, to go back to
FROM_FILE = {key: getattr(settings, key) for key in FIELDS}


def apply_limits() -> None:
    for name in ("uploads", "comments", "tag_changes", "wiki_edits", "votes", "flags", "reports", "signups", "messages"):
        getattr(ratelimit, name).limit = getattr(settings, f"limit_{name}")
    ratelimit.new_uploads.limit, ratelimit.new_comments.limit = settings.new_limit_uploads, settings.new_limit_comments
    ratelimit.new_messages.limit = settings.new_limit_messages


def load(db: Session) -> None:
    for key in FIELDS:
        row = db.get(KeyValue, key)
        if row is not None:
            try:
                setattr(settings, key, _check(FIELDS[key], row.value))
            except ServiceError:
                pass                                   # a value an older version allowed: keep the file's
    apply_limits()


def saved(db: Session) -> set[str]:
    """Which settings were changed here, rather than coming from config.toml."""
    return {key for key in FIELDS if db.get(KeyValue, key) is not None}


def _check(field: Field, raw):
    if field.kind == "bool":
        return raw in (True, "true", "1", "on", "yes")
    if field.kind == "choice":
        if raw not in dict(field.choices):
            raise ServiceError(f"{field.label}: that isn't one of the choices.")
        return raw
    if field.kind == "number":
        try:
            number = int(str(raw).strip())
        except ValueError:
            raise ServiceError(f"{field.label}: give a whole number.") from None
        if not field.low <= number <= field.high:
            raise ServiceError(f"{field.label}: give a number from {field.low:,} to {field.high:,}.")
        return number
    if field.kind == "lines":
        return "\n".join(e for e in (line.strip() for line in clean_text(str(raw), 20_000).split("\n")) if e)
    text = clean_line(str(raw), 300)
    if field.key == "name" and not text:
        raise ServiceError("The site needs a name.")
    return _parse(field.key, text, DEFAULTS[field.key])


def _shown(value) -> str:
    return ("on" if value else "off") if isinstance(value, bool) else f"“{value}”" if isinstance(value, str) else f"{value:,}"


def _change(field: Field, before, after) -> str:
    if field.kind == "lines":                     # a list may be long, and its words aren't for showing to everyone
        from .filters import entries
        old, new = set(entries(before)), set(entries(after))
        return (f"{field.label.lower()} words: {len(new - old)} added, {len(old - new)} taken off")
    return f"{field.label.lower()} from {_shown(before)} to {_shown(after)}"


def save(db: Session, user: User, section: str, form: dict) -> list[str]:
    """Save one section of the admin page. Missing check boxes are off. Returns what changed, as words for the log."""
    from .boorus import _save, log
    if not user.is_admin:
        raise ServiceError("Only admins can do that.", 403)
    if section not in SECTIONS:
        raise ServiceError("There's no such section.", 404)
    wanted = {f.key: _check(f, form.get(f.key, False if f.kind == "bool" else "")) for f in SECTIONS[section][2]}
    changed = []
    for key, value in wanted.items():
        if value != getattr(settings, key):
            changed.append(_change(FIELDS[key], getattr(settings, key), value))
        _save(db, key, str(value).lower() if isinstance(value, bool) else str(value))
    if changed:
        log(db, None, user, "changed " + "; ".join(changed))
    db.commit()
    for key, value in wanted.items():
        setattr(settings, key, value)
    apply_limits()
    if section == "addresses":
        from .addresses import forget_old
        forget_old(db)
    return changed


def reset(db: Session, user: User, section: str) -> None:
    """Go back to config.toml's values for one section."""
    from .boorus import log
    if not user.is_admin:
        raise ServiceError("Only admins can do that.", 403)
    if section not in SECTIONS:
        raise ServiceError("There's no such section.", 404)
    for field in SECTIONS[section][2]:
        if (row := db.get(KeyValue, field.key)) is not None:
            db.delete(row)
    log(db, None, user, f"put back config.toml's settings for {SECTIONS[section][0].lower()}")
    db.commit()
    for field in SECTIONS[section][2]:
        setattr(settings, field.key, FROM_FILE[field.key])
    apply_limits()
