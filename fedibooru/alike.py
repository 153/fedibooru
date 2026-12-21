"""Pictures that look alike: copies that aren't the same file, such as one resized, saved again or cropped a little.

Each picture gets a fingerprint of how it looks: shrunk to 9 × 8 grey dots, each dot says whether it's lighter than
the one to its right. That's 64 yes-or-no answers, kept as one number. Two pictures that look alike give nearly the same
answers, so the number of answers that differ (the distance) says how alike they are. Pairs close enough are noted when
a picture comes in, so a booru's moderators can see them without the server comparing everything each time."""
from __future__ import annotations

import io
import logging
from dataclasses import dataclass, field

from PIL import Image
from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from . import files
from .models import Booru, LookAlike, Post

log = logging.getLogger(__name__)

SAME, VERY, CLOSE = 2, 6, 10       # distances: the same picture to the eye, very close, close
NEAR = {"same": SAME, "very": VERY, "close": CLOSE}
LIVE = ("live", "held")


def _signed(value: int) -> int:
    """SQLite keeps whole numbers of up to 63 bits and a sign."""
    return value - (1 << 64) if value >= 1 << 63 else value


def fingerprint(img: Image.Image) -> int:
    img.seek(0)
    if img.mode in ("RGBA", "LA", "P") or img.has_transparency_data:
        flat = Image.new("RGB", img.size, (255, 255, 255))
        flat.paste(img.convert("RGBA"), mask=img.convert("RGBA").getchannel("A"))
        img = flat
    dots = img.convert("L").resize((9, 8), Image.Resampling.LANCZOS).tobytes()          # one byte a dot
    value = 0
    for row in range(8):
        for col in range(8):
            value = value << 1 | (dots[row * 9 + col] > dots[row * 9 + col + 1])
    return _signed(value)


_blank_video: int | None = None


def of_post(post: Post) -> int | None:
    """A post's fingerprint, worked out from its file, or for a video its thumbnail. Sound has none, nor a video whose
    thumbnail is only the play sign, as every such video would look alike."""
    global _blank_video
    try:
        if post.kind == "picture":
            return fingerprint(Image.open(files.path(post.sha256, post.ext)))
        if post.kind == "video":
            thumb = files.thumb_path(post.sha256)
            if not thumb.exists():
                return None
            if _blank_video is None:
                _blank_video = fingerprint(Image.open(io.BytesIO(files._tile("video"))))
            found = fingerprint(Image.open(thumb))
            return None if found == _blank_video else found
    except Exception:                          # a file that's gone or can't be read: no fingerprint, nothing else breaks
        log.warning("couldn't fingerprint post %s", post.id, exc_info=True)
    return None


def distance(a: int, b: int) -> int:
    return ((a ^ b) & ((1 << 64) - 1)).bit_count()


def note(db: Session, post: Post) -> list[tuple[Post, int]]:
    """Fingerprint a new post, and note the posts in its booru that look like it. Returns them, the closest first.
    The caller commits."""
    if not post.booru.local:
        return []
    if post.look is None:
        post.look = of_post(post)
    if post.look is None:
        return []
    near = []
    for other_id, look in db.execute(select(Post.id, Post.look).where(
            Post.booru_id == post.booru_id, Post.status.in_(LIVE), Post.look.is_not(None), Post.id != post.id)):
        d = distance(post.look, look)
        if d <= CLOSE:
            near.append((other_id, d))
    _keep_pairs(db, post.booru_id, [(min(post.id, o), max(post.id, o), d) for o, d in near])
    near.sort(key=lambda n: n[1])
    return [(db.get(Post, o), d) for o, d in near]


def _keep_pairs(db: Session, booru_id: int, pairs) -> None:
    if not pairs:
        return
    ids = {a for a, _, _ in pairs} | {b for _, b, _ in pairs}
    have = {(a, b) for a, b in db.execute(select(LookAlike.a_id, LookAlike.b_id).where(
        LookAlike.booru_id == booru_id, LookAlike.a_id.in_(ids), LookAlike.b_id.in_(ids)))}
    for a, b, d in pairs:
        if (a, b) not in have:
            db.add(LookAlike(booru_id=booru_id, a_id=a, b_id=b, distance=d))
            have.add((a, b))
    db.flush()


def catch_up(db: Session, booru: Booru, say=print) -> tuple[int, int]:
    """Fingerprint a booru's posts that have none yet (after an upgrade, or an import) and note the look-alikes among
    all of them. Returns how many were fingerprinted and how many pairs were found."""
    done = 0
    for post in db.scalars(select(Post).where(Post.booru_id == booru.id, Post.status.in_(LIVE), Post.look.is_(None))):
        post.look = of_post(post)
        done += 1
        if done % 500 == 0:
            db.commit()
            say(f"  {done} fingerprinted…")
    db.commit()
    looks = list(db.execute(select(Post.id, Post.look).where(Post.booru_id == booru.id, Post.status.in_(LIVE), Post.look.is_not(None))))
    # Two looks within CLOSE of each other agree on at least one of CLOSE + 1 slices of their 64 bits, so only posts
    # that share a slice need comparing.
    slices = CLOSE + 1
    edges = [round(64 * i / slices) for i in range(slices + 1)]
    seen, pairs = set(), []
    for i in range(slices):
        width, shift = edges[i + 1] - edges[i], 64 - edges[i + 1]
        buckets: dict[int, list] = {}
        for post_id, look in looks:
            buckets.setdefault((look >> shift) & ((1 << width) - 1), []).append((post_id, look))
        for group in buckets.values():
            for x in range(len(group)):
                for y in range(x + 1, len(group)):
                    (a, la), (b, lb) = sorted((group[x], group[y]))
                    if (a, b) not in seen and (d := distance(la, lb)) <= CLOSE:
                        seen.add((a, b))
                        pairs.append((a, b, d))
    for start in range(0, len(pairs), 500):
        _keep_pairs(db, booru.id, pairs[start:start + 500])
    db.commit()
    return done, len(pairs)


# ---- for moderators: groups of look-alikes ------------------------------------------------------------------------


@dataclass
class Group:
    posts: list[Post]
    closest: int
    pair_ids: list[int] = field(default_factory=list)

    @property
    def best(self) -> int:
        """The one to keep, unless a moderator says otherwise: the biggest, then the best liked, then the oldest."""
        return max(self.posts, key=lambda p: ((p.width or 0) * (p.height or 0), p.size, p.fav_count, -p.number)).number


def _pairs(db: Session, booru: Booru, most: int):
    a, b = Post.__table__.alias("a"), Post.__table__.alias("b")
    return db.execute(select(LookAlike.id, LookAlike.a_id, LookAlike.b_id, LookAlike.distance)
                      .join(a, a.c.id == LookAlike.a_id).join(b, b.c.id == LookAlike.b_id)
                      .where(LookAlike.booru_id == booru.id, LookAlike.dismissed.is_(False), LookAlike.distance <= most,
                             a.c.status.in_(LIVE), b.c.status.in_(LIVE))).all()


def count(db: Session, booru_ids, most: int = VERY) -> dict[int, int]:
    """How many pairs wait for a look, in each of these boorus."""
    from sqlalchemy import func
    a, b = Post.__table__.alias("a"), Post.__table__.alias("b")
    return dict(db.execute(select(LookAlike.booru_id, func.count()).join(a, a.c.id == LookAlike.a_id).join(b, b.c.id == LookAlike.b_id)
                           .where(LookAlike.booru_id.in_(booru_ids), LookAlike.dismissed.is_(False), LookAlike.distance <= most,
                                  a.c.status.in_(LIVE), b.c.status.in_(LIVE)).group_by(LookAlike.booru_id)).all())


def groups(db: Session, booru: Booru, most: int = VERY) -> list[Group]:
    """Posts that look alike, in groups: A like B and B like C puts all three together. The closest groups first,
    then the newest."""
    parent: dict[int, int] = {}

    def top(x: int) -> int:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    rows = _pairs(db, booru, most)
    for _, a, b, _ in rows:
        parent[top(a)] = top(b)
    members: dict[int, list[int]] = {}
    for x in parent:
        members.setdefault(top(x), []).append(x)
    closest: dict[int, int] = {}
    pair_ids: dict[int, list[int]] = {}
    for pair_id, a, _, d in rows:
        root = top(a)
        closest[root] = min(closest.get(root, 64), d)
        pair_ids.setdefault(root, []).append(pair_id)
    found = {p.id: p for p in db.scalars(select(Post).where(Post.id.in_(list(parent))))}
    out = [Group(sorted((found[i] for i in ids), key=lambda p: p.number), closest[root], pair_ids[root])
           for root, ids in members.items()]
    return sorted(out, key=lambda g: (g.closest, -max(p.number for p in g.posts)))


def dismiss(db: Session, booru: Booru, post_ids: list[int]) -> int:
    """They aren't copies: their pairs aren't shown again."""
    done = db.execute(update(LookAlike).where(LookAlike.booru_id == booru.id, LookAlike.a_id.in_(post_ids),
                                              LookAlike.b_id.in_(post_ids)).values(dismissed=True)).rowcount
    db.commit()
    return done


def near(db: Session, post: Post, most: int = CLOSE) -> list[tuple[Post, int]]:
    """The posts that look like this one, the closest first, live or waiting; the caller says who may see them."""
    rows = db.execute(select(LookAlike.a_id, LookAlike.b_id, LookAlike.distance).where(
        or_(LookAlike.a_id == post.id, LookAlike.b_id == post.id), LookAlike.distance <= most)).all()
    found = []
    for a, b, d in sorted(rows, key=lambda r: r[2]):
        other = db.get(Post, b if a == post.id else a)
        if other is not None and other.status in LIVE:
            found.append((other, d))
    return found


def words(d: int) -> str:
    return "the same picture" if d <= SAME else "very close" if d <= VERY else "close"


def fold_into(db: Session, user, kept: Post, copy: Post) -> None:
    """Before a copy goes: whoever kept it as a favourite keeps the one that stays, and tags it had that the kept one
    hasn't are added. The caller commits."""
    from . import tags
    from .models import Favourite, TagChange
    have = set(db.scalars(select(Favourite.user_id).where(Favourite.post_id == kept.id)))
    moved = 0
    for fav in db.scalars(select(Favourite).where(Favourite.post_id == copy.id)).all():
        if fav.user_id not in have:
            db.add(Favourite(user_id=fav.user_id, post_id=kept.id, created_at=fav.created_at))
            moved += 1
    if moved:
        kept.fav_count = Post.fav_count + moved
    mine = set(tags.names_of(db, kept))
    extra = {t.name: t.type for t in tags.of(db, copy) if t.name not in mine and t.name != tags.UNTAGGED}
    if extra:
        added = tags.put(db, kept, extra, retype=False)
        if added:
            db.add(TagChange(post_id=kept.id, user_id=user.id, added=" ".join(added), note=f"from post {copy.number}, a copy"))
            if tags.UNTAGGED in mine:
                tags.take(db, kept, [tags.UNTAGGED])
    db.flush()
