"""Bringing a Shimmie2 booru over. tools/shimmie-export.php packs it on the old server, and this unpacks it.

It can be run again on the same file: what's already here is left alone. Other servers aren't told about each post,
which would flood them with years of pictures. They find them when they copy the booru's older posts.
"""

from __future__ import annotations

import json
import re
import tarfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import files, posts, tags, urls
from .comments import MOST
from .config import RATINGS, settings
from .errors import ServiceError
from .models import Booru, Comment, KeyValue, Post, TagChange, User, utcnow
from .text import clean_line, clean_text, clean_url

FORMAT, VERSION = "fedibooru-shimmie-export", 1
LARGEST = 200_000_000                # bytes; more than upload_max_mb, since these were accepted once already


@dataclass
class Result:
    added: int = 0
    already: int = 0
    skipped: Counter = field(default_factory=Counter)        # why: how many
    problems: list[str] = field(default_factory=list)        # about single posts
    comments: int = 0
    comments_left: int = 0
    names: Counter = field(default_factory=Counter)          # uploaders in Shimmie nobody here was named for
    left_out: dict = field(default_factory=dict)             # what the exporter left out
    complete: bool = False
    kept_numbers: bool = True
    aliases: int = 0                                         # added
    aliases_skipped: list[str] = field(default_factory=list)
    implications: int = 0


def _when(text) -> datetime:
    try:
        when = datetime.fromisoformat(re.sub(r"([+-]\d\d)$", r"\1:00", str(text).strip()))
        if when.tzinfo:
            when = when.astimezone(timezone.utc).replace(tzinfo=None)
        return when if 1990 <= when.year and when <= utcnow() else utcnow()
    except ValueError:
        return utcnow()


def tag_names(given: list) -> dict[str, str | None]:
    """Shimmie's tags as they're kept here, with their types."""
    found: dict[str, str | None] = {}
    for word in given:
        prefix, colon, rest = str(word).partition(":")
        kind = tags.PREFIXES.get(prefix.lower()) if colon and rest else None
        name = tags.clean_name(rest if kind else str(word))
        if ":" in name and name.split(":", 1)[0] in tags.SEARCH_WORDS:
            name = name.replace(":", "_", 1)                 # it would mean something else in a search
        if name:
            found[name] = kind or found.get(name)
    if bad := tags.forbidden().intersection(found):
        raise ServiceError(f"has the forbidden tag {sorted(bad)[0]}")
    if len(found) > 1:
        found.pop(tags.UNTAGGED, None)
    first = sorted(found, key=lambda n: found[n] is None)[:settings.max_tags]       # those with a type matter most
    return {n: found[n] for n in first} or {tags.UNTAGGED: None}


def _rating(letter, booru: Booru, unrated: str) -> tuple[str | None, str]:
    """The rating, or None and why the post is skipped."""
    rating = {"s": "safe", "q": "questionable", "e": "explicit"}.get(str(letter).lower()) or unrated
    if not rating:
        return None, "not rated"
    if RATINGS.index(rating) > min(RATINGS.index(booru.max_rating), RATINGS.index(settings.max_rating)):
        return None, f"rated {rating}, which this booru doesn't take"
    return rating, ""


def _read(tar: tarfile.TarFile, member: tarfile.TarInfo, most: int) -> bytes:
    if member.size > most:
        raise ServiceError(f"is larger than {most // 1_000_000} MB")
    return tar.extractfile(member).read()


def run(db: Session, file: str, booru: Booru, uploader: User, people: dict[str, User], unrated: str = "", check: bool = False,
        progress: Callable[[int, int], None] = lambda n, total: None) -> Result:
    """`people`: accounts here by their name in Shimmie. `check`: only say what would happen."""
    result = Result()
    state = db.get(KeyValue, f"shimmie:{booru.id}")          # whether an earlier run kept Shimmie's numbers
    result.kept_numbers = state.value == "keep" if state else booru.last_number == 0
    people = {name.lower(): user for name, user in people.items()}
    try:
        with tarfile.open(file, "r|*") as tar:               # read from start to end; nothing is unpacked to disk
            first = tar.next()
            head = json.loads(_read(tar, first, 1_000_000)) if first is not None and first.name == "shimmie.json" else {}
            if head.get("format") != FORMAT:
                raise ServiceError("This file wasn't made by shimmie-export.php.")
            if head.get("version") != VERSION:
                raise ServiceError("This file was made by another version of shimmie-export.php. Use the one that came with this Fedibooru.")
            if state is None and not check:
                db.add(KeyValue(key=f"shimmie:{booru.id}", value="keep" if result.kept_numbers else "new"))
                db.commit()
            about, seen = None, 0
            while (member := tar.next()) is not None:
                if member.name == "implications.json":
                    _implications(db, booru, json.loads(_read(tar, member, 50_000_000)), check, result)
                elif member.name == "aliases.json":
                    _aliases(db, booru, json.loads(_read(tar, member, 50_000_000)), check, result)
                elif member.name == "end.json":
                    result.left_out, result.complete = json.loads(_read(tar, member, 1_000_000)).get("left_out", {}), True
                elif member.name.endswith(".json"):
                    about = json.loads(_read(tar, member, 50_000_000))
                elif about is not None:
                    seen += 1
                    try:
                        _one(db, tar, member, about, booru, uploader, people, unrated, check, result)
                    except ServiceError as e:
                        db.rollback()
                        result.skipped["a problem with the post"] += 1
                        result.problems.append(f"Post {about.get('id')}: {e.message}")
                    except (tarfile.TarError, EOFError, OSError):
                        raise
                    except Exception as e:                     # one odd post mustn't stop the rest
                        db.rollback()
                        result.skipped["a problem with the post"] += 1
                        result.problems.append(f"Post {about.get('id')}: {type(e).__name__}: {e}")
                    about = None
                    progress(seen, int(head.get("posts") or 0))
    except (tarfile.TarError, EOFError, OSError, ValueError) as e:
        if isinstance(e, FileNotFoundError):
            raise ServiceError(f"There's no file {file}.") from None
        result.problems.append(f"The file stops in the middle or is damaged: {e}")
        result.complete = False
    return result


def _aliases(db: Session, booru: Booru, pairs, check: bool, result: Result) -> None:
    """Shimmie's aliases, made before any post comes in, so that their tags are written the new way."""
    from . import aliases
    from .models import TagAlias
    have = {old for old, in db.execute(select(TagAlias.old_name).where(TagAlias.booru_id == booru.id))}
    for pair in pairs if isinstance(pairs, list) else []:
        if not (isinstance(pair, list) and len(pair) == 2):
            continue
        old, new = (str(p) for p in pair)
        if tags.clean_name(old.split(":", 1)[-1]) in have:
            continue
        try:
            if check:
                aliases.check_names(old, new)
            else:
                aliases.add_alias(db, None, booru, old, new, moderated=False)
            result.aliases += 1
        except ServiceError as e:
            db.rollback()
            result.aliases_skipped.append(f"{old} → {new}: {e.message}")


def _implications(db: Session, booru: Booru, pairs, check: bool, result: Result) -> None:
    """Shimmie's auto tags: a post with the first gets the second."""
    from . import aliases
    for pair in pairs if isinstance(pairs, list) else []:
        if not (isinstance(pair, list) and len(pair) == 2):
            continue
        name, implies = (str(p) for p in pair)
        try:
            if check:
                aliases.check_names(name, implies)
            else:
                aliases.add_implication(db, None, booru, name, implies, moderated=False)
            result.implications += 1
        except ServiceError as e:
            db.rollback()
            if "already implies" not in e.message:                 # from an earlier run
                result.aliases_skipped.append(f"{name} → {implies}: {e.message}")


def _one(db: Session, tar: tarfile.TarFile, member: tarfile.TarInfo, about: dict, booru: Booru, uploader: User,
         people: dict[str, User], unrated: str, check: bool, result: Result) -> None:
    rating, why = _rating(about.get("rating"), booru, unrated)
    if rating is None:
        result.skipped[why] += 1
        return
    names = tag_names(about.get("tags") or [])
    picture = files.read(_read(tar, member, LARGEST), LARGEST)
    if posts.is_banned(db, picture.sha256, booru):
        result.skipped["banned here"] += 1
        return
    if db.scalar(select(Post.id).where(Post.booru_id == booru.id, Post.sha256 == picture.sha256).limit(1)) is not None:
        result.already += 1                                  # or it was, and has been removed
        return
    by, comments = clean_line(str(about.get("by") or ""), 80), about.get("comments") or []
    known = [c for c in comments if str(c.get("by")).lower() in people and clean_text(str(c.get("text")), MOST)]
    if by.lower() not in people:
        result.names[by or "(deleted)"] += 1
    if not check:
        files.save(picture)                                  # before the database is locked: it takes the longest
        number = int(about["id"]) if result.kept_numbers else 0
        # From here on nobody else can write, so the number stays free.
        db.execute(Booru.__table__.update().where(Booru.id == booru.id).values(last_number=Booru.last_number))
        db.refresh(booru)
        if not number or posts.get(db, booru, number) is not None:
            number = booru.last_number + 1
        when = _when(about.get("posted"))
        post = Post(booru_id=booru.id, number=number, ap_id=urls.post(booru.name, number),
                    uploader_id=people.get(by.lower(), uploader).id, status="live", sha256=picture.sha256, ext=picture.ext,
                    media_type=picture.media_type, size=len(picture.data), width=picture.width, height=picture.height,
                    rating=rating, source=_source(about.get("source")), description=clean_text(str(about.get("title") or ""), 500),
                    tags_locked=bool(about.get("locked")), sort=posts.sort_key(when), published_at=when, updated_at=when, score=0)
        post.booru = booru
        db.add(post)
        db.flush()
        added = tags.put(db, post, names, retype=False)
        note = f"imported from Shimmie, where it was post {about['id']}" + (f" by {by}" if by else "")
        db.add(TagChange(post_id=post.id, user_id=uploader.id, added=" ".join(added), note=note))
        for c in known:
            db.add(Comment(ap_id=urls.new_comment(), post_id=post.id, author_id=people[str(c["by"]).lower()].id, status="shown",
                           text=clean_text(str(c["text"]), MOST), published_at=_when(c.get("posted"))))
        booru.last_number, booru.post_count = max(booru.last_number, number), Booru.post_count + 1
        db.commit()
    result.added += 1
    result.comments += len(known)
    result.comments_left += len(comments) - len(known)


def _source(value) -> str:
    """Shimmie also took addresses without http:// in front."""
    value = str(value or "").strip()
    if re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/\S*)?", value, re.I):
        value = f"https://{value}"
    return clean_url(value)
