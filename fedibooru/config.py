"""Settings, read once at start from config.toml (see config.example.toml).

Each can also be given as an environment variable, FEDIBOORU_<KEY>, which wins over the file.
FEDIBOORU_CONFIG points at a different file.
"""

from __future__ import annotations

import os
import re
import secrets
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

CONFIG_PATH = Path(os.environ.get("FEDIBOORU_CONFIG", "config.toml"))
RATINGS = ("safe", "questionable", "explicit")

DEFAULTS: dict[str, Any] = {
    # the site
    "name": "Fedibooru",
    "contact": "",                # an address for reports and takedown requests
    "open_signups": True,
    "captcha": True,
    # what may be posted
    "max_rating": "safe",         # the highest rating any booru here can allow, and that's copied from elsewhere
    # tags that can't be put on a post, nor come from elsewhere: what they stand for is forbidden (DESIGN.md, section 6)
    "forbidden_tags": "loli lolicon lolita_hentai shota shotacon toddlercon child_porn child_pornography csam cp jailbait",
    # limits
    "booru_creation": "members",  # or "admins"
    "boorus_per_day": 3,
    "newcomer_uploads": 3,        # approved uploads to a booru before someone is no longer reviewed there
    "trust_removals": 3,          # this many of someone's last 10 uploads to a booru removed, and they're reviewed again; 0: never
    "newcomer_waiting": 5,        # posts someone who's reviewed can have waiting in a booru, to begin with; 0: no limit
    "upload_max_mb": 10,
    "person_storage_mb": 1000,    # 0: no limit
    "booru_storage_mb": 10000,    # 0: no limit
    "max_tags": 200,
    # for a flood of spam: see the admin page
    "read_only": False,           # only moderators and admins can post, comment, tag or vote
    "hold_new_days": 0,           # hold everything from accounts younger than this, on every booru; 0: don't
    "federation_paused": False,   # tell other servers to send again later
    "notice": "",                 # shown at the top of every page
    # new accounts, for their first hours
    "new_account_hours": 24,      # 0: no account counts as new
    "new_limit_uploads": 10,      # per new account, in 10 minutes
    "new_limit_comments": 5,      # per new account, in 10 minutes
    "blocked_words": "",          # refused anywhere: one a line. See filters.py
    "held_words": "",             # uploads and comments with these wait for a moderator
    "invites_from_members": False,
    "keep_addresses_days": 30,    # how long to keep the address of sign-ups and logins; 0: don't. See addresses.py  # whether people with accounts here, not new ones, can invite others
    "new_account_links": False,   # whether new accounts may put links in comments, descriptions, wiki pages and profiles
    # pages
    "posts_per_page": 42,         # a booru can choose its own
    "comments_per_page": 30,
    # how many times someone may do something before they must wait (0: no limit)
    "limit_uploads": 60,          # per person, in 10 minutes
    "limit_comments": 20,         # per person, in 10 minutes
    "limit_tag_changes": 200,     # per person, in 10 minutes
    "limit_wiki_edits": 30,       # per person, in an hour
    "limit_votes": 300,           # per person, in an hour
    "limit_flags": 10,            # per person, in an hour
    "limit_messages": 30,         # direct messages per person, in an hour
    "new_limit_messages": 5,      # by a new account, in an hour, besides the above
    "limit_reports": 10,          # per address, in an hour
    "limit_signups": 10,          # per address, in an hour
    # the server
    "base_url": "http://localhost:8000",
    "subdomains": False,          # boorus are also at NAME.your.domain. Needs a wildcard DNS record and certificate
    "host": "127.0.0.1",
    "port": 8000,
    "db": "fedibooru.db",
    "files": "files",             # the folder for pictures and thumbnails
    "secret": "",
    "proxy_headers": False,
    "allow_private": False,       # federate with http:// and private addresses (testing only)
    "delivery": True,             # run the background worker
    "retry_base": 30.0,           # seconds before the first delivery retry
    "resend_after": 3600.0,       # seconds without an answer before a proposal is sent again
}


def _parse(key: str, value: Any, default: Any) -> Any:
    if key == "forbidden_tags" and isinstance(value, list):        # a TOML list of tags, or one string of them
        value = " ".join(str(v) for v in value)
    try:
        if isinstance(default, bool):
            if isinstance(value, str):
                low = value.strip().lower()
                if low not in ("1", "true", "yes", "on", "0", "false", "no", "off"):
                    raise ValueError
                return low in ("1", "true", "yes", "on")
            if not isinstance(value, (bool, int)):
                raise ValueError
            return bool(value)
        if isinstance(default, (int, float)):
            number = type(default)(value)
            if number < 0 or (key in ("posts_per_page", "comments_per_page") and not 1 <= number <= 500):
                raise ValueError
            return number
    except (TypeError, ValueError):
        raise SystemExit(f"fedibooru: {key} has a value it can't use: {value!r}") from None
    text = str(value).strip()
    if key == "base_url":
        text = text.rstrip("/")
        if not re.fullmatch(r"https?://[^/\s]+", text):
            raise SystemExit("fedibooru: base_url must be an address like https://booru.example.com")
    if key == "booru_creation" and text not in ("members", "admins"):
        raise SystemExit('fedibooru: booru_creation must be "members" or "admins"')
    if key == "max_rating" and text not in RATINGS:
        raise SystemExit('fedibooru: max_rating must be "safe", "questionable" or "explicit"')
    return text


class Settings:
    name: str
    contact: str
    open_signups: bool
    captcha: bool
    max_rating: str
    forbidden_tags: str
    booru_creation: str
    boorus_per_day: int
    newcomer_uploads: int
    trust_removals: int
    newcomer_waiting: int
    upload_max_mb: int
    person_storage_mb: int
    booru_storage_mb: int
    max_tags: int
    read_only: bool
    hold_new_days: int
    federation_paused: bool
    notice: str
    new_account_hours: int
    new_limit_uploads: int
    new_limit_comments: int
    blocked_words: str
    held_words: str
    invites_from_members: bool
    keep_addresses_days: int
    new_account_links: bool
    posts_per_page: int
    comments_per_page: int
    limit_uploads: int
    limit_comments: int
    limit_tag_changes: int
    limit_wiki_edits: int
    limit_votes: int
    limit_flags: int
    limit_messages: int
    new_limit_messages: int
    limit_reports: int
    limit_signups: int
    base_url: str
    subdomains: bool
    host: str
    port: int
    db: str
    files: str
    secret: str
    proxy_headers: bool
    allow_private: bool
    delivery: bool
    retry_base: float
    resend_after: float

    def __init__(self) -> None:
        try:
            with CONFIG_PATH.open("rb") as f:
                file = tomllib.load(f)
        except FileNotFoundError:
            file = {}
        except tomllib.TOMLDecodeError as e:
            raise SystemExit(f"fedibooru: cannot read {CONFIG_PATH}: {e}") from None
        unknown = set(file) - set(DEFAULTS)
        if unknown:
            raise SystemExit(f"fedibooru: {CONFIG_PATH} has settings it doesn't know: {', '.join(sorted(unknown))}")
        for key, default in DEFAULTS.items():
            raw = os.environ.get("FEDIBOORU_" + key.upper()) or file.get(key, default)
            setattr(self, key, _parse(key, raw, default))
        if self.subdomains and not re.fullmatch(r"([a-z0-9-]+\.)+[a-z][a-z0-9-]*(:\d+)?", self.domain):
            raise SystemExit("fedibooru: subdomains needs a base_url with a domain name in it, like https://booru.example.com")
        self.secret_is_random = not self.secret
        if not self.secret:
            self.secret = secrets.token_hex(32)

    @property
    def domain(self) -> str:
        """The part of addresses after the @, with the port if it isn't the usual one."""
        return urlsplit(self.base_url).netloc.lower()

    @property
    def secure_cookies(self) -> bool:
        return self.base_url.startswith("https://")

    @property
    def upload_max_bytes(self) -> int:
        return self.upload_max_mb * 1_000_000


settings = Settings()
