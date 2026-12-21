"""Someone's own page: a picture, a banner, links, a colour, their own CSS, and posts they choose to show first.

Other software sees the picture as the actor's icon, the banner as its image, and the links as PropertyValue
attachments, as Mastodon shows them.
"""

from __future__ import annotations

import json
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import boorus, files
from .errors import ServiceError
from .filters import refuse
from .models import Post, User
from .text import clean_line

MOST_LINKS, MOST_SHOWCASE = 4, 12
BANNER = 1500


def set_pictures(db: Session, user: User, avatar: bytes | None = None, banner: bytes | None = None,
                 drop_avatar: bool = False, drop_banner: bool = False) -> None:
    if avatar:
        user.avatar = files.save_logo(avatar)
    elif drop_avatar:
        user.avatar = None
    if banner:
        user.banner = files.save_banner(banner)
    elif drop_banner:
        user.banner = None
    db.commit()


def set_links(db: Session, user: User, labels: list[str], values: list[str]) -> None:
    """Up to four, each a label and a link or a few words, as in "Art: https://example.com"."""
    pairs = []
    for label, value in zip(labels, values):
        label, value = clean_line(label, 30), clean_line(value, 200)
        if not label and not value:
            continue
        if not label or not value:
            raise ServiceError("Each link needs a label and what it says or where it goes.")
        pairs.append([label, value])
    if len(pairs) > MOST_LINKS:
        raise ServiceError(f"Up to {MOST_LINKS} links.")
    before = " ".join(v for _, v in user.link_list)
    text = " ".join(f"{a} {b}" for a, b in pairs)
    boorus.check_links(db, user, None, text, before=before)
    refuse(db, user, None, text, queue=False, before=before)
    user.links = json.dumps(pairs, ensure_ascii=False)
    db.commit()


def set_look(db: Session, user: User, page_accent: str, show_favourites: bool) -> None:
    if page_accent and page_accent not in boorus.ACCENTS:
        raise ServiceError("That isn't one of the choices.")
    user.page_accent, user.show_favourites = page_accent, bool(show_favourites)
    db.commit()


def set_css(db: Session, user: User, text: str) -> None:
    """The same rules as a booru's CSS: nothing loaded from elsewhere. See boorus.CSS_REFUSED."""
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", (text or "").replace("\r\n", "\n")).strip()
    if len(text) > boorus.CSS_MOST:
        raise ServiceError(f"That's more than {boorus.CSS_MOST:,} characters of CSS.")
    if bad := boorus.CSS_REFUSED.search(text):
        line = text.count("\n", 0, bad.start()) + 1
        raise ServiceError(f"Line {line} has “{bad.group(0)}”. Your page's CSS can't load anything from elsewhere, "
                           "nor use backslashes: use your picture and banner instead.")
    user.page_css = text
    db.commit()


def showcase_ids(user: User) -> list[int]:
    return [int(n) for n in user.showcase.split() if n.isdigit()][:MOST_SHOWCASE]


def showcased(db: Session, user: User, ratings: list[str]) -> list[Post]:
    """The posts they chose to show first, in their order, that the viewer may see."""
    ids = showcase_ids(user)
    found = {p.id: p for p in db.scalars(select(Post).where(Post.id.in_(ids), Post.status == "live", Post.hidden.is_(False),
                                                             Post.rating.in_(ratings)))}
    return [found[i] for i in ids if i in found]


def toggle_showcase(db: Session, user: User, post: Post) -> bool:
    """Add a post to their page, or take it off. Says whether it's on it now."""
    ids = showcase_ids(user)
    if post.id in ids:
        ids.remove(post.id)
        on = False
    else:
        if post.status != "live":
            raise ServiceError("Only posts that are shown can go on your page.")
        if len(ids) >= MOST_SHOWCASE:
            raise ServiceError(f"Your page shows up to {MOST_SHOWCASE} posts. Take one off first.")
        ids.append(post.id)
        on = True
    user.showcase = " ".join(map(str, ids))
    db.commit()
    return on


def move_in_showcase(db: Session, user: User, post_id: int, step: int) -> None:
    ids = showcase_ids(user)
    if post_id in ids:
        i = ids.index(post_id)
        j = max(0, min(len(ids) - 1, i + step))
        ids[i], ids[j] = ids[j], ids[i]
        user.showcase = " ".join(map(str, ids))
        db.commit()
