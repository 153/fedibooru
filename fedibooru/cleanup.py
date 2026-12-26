"""Cleaning up after someone in one step: what a spammer leaves behind. An admin does it for every booru on this
server and suspends them; a moderator does it for one booru and bans them there. Either sees first what will go.

Only boorus here are cleaned: other servers decide for their own. Their favourites stay, as do changes they made to a
post's source or description, which aren't kept in full; tags, ratings and wiki pages go back to what they were.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import accounts, boorus, comments, posts, pools, suggestions
from .errors import ServiceError
from .models import Booru, Comment, CommentVote, Flag, Pool, Post, TagChange, TagWiki, User, Vote

MOST = 2000                     # of each kind in one go; the rest are left for the next


@dataclass
class Plan:
    who: User
    booru: Booru | None                            # None: every booru here
    posts: list[Post] = field(default_factory=list)
    comments: list[Comment] = field(default_factory=list)
    tag_changes: list[TagChange] = field(default_factory=list)   # on posts that stay, newest first
    wiki: list[tuple[Booru, str, TagWiki | None]] = field(default_factory=list)   # pages to put back, to this version
    pools: list[Pool] = field(default_factory=list)
    votes: int = 0
    flags: int = 0
    suggestions: int = 0                           # of aliases and implications, with comments and votes on them
    more: bool = False                             # there's more than one go can do

    @property
    def empty(self) -> bool:
        return not (self.posts or self.comments or self.tag_changes or self.wiki or self.pools or self.votes or self.flags
                    or self.suggestions)


def _in_scope(booru: Booru | None):
    """Posts in the booru, or in any booru here."""
    return Post.booru_id == booru.id if booru is not None else Post.booru_id.in_(select(Booru.id).where(Booru.local))


def may_clean(db: Session, user: User, who: User, booru: Booru | None) -> None:
    if booru is None:
        if not user.is_admin:
            raise ServiceError("Only admins can do that.", 403)
    else:
        boorus.must_moderate(db, user, booru)
    if who.id == user.id:
        raise ServiceError("That's you.")
    if (who.local and who.is_admin) or (booru is not None and boorus.moderates(db, who, booru)):
        raise ServiceError("Admins and this booru's moderators can't be cleaned up after. Take away their role first.", 403)


def plan(db: Session, user: User, who: User, booru: Booru | None) -> Plan:
    may_clean(db, user, who, booru)
    scope = _in_scope(booru)
    out = Plan(who=who, booru=booru)
    out.posts = list(db.scalars(select(Post).where(scope, Post.uploader_id == who.id, Post.status.in_(("live", "held")))
                                .order_by(Post.id.desc()).limit(MOST + 1)))
    out.comments = list(db.scalars(select(Comment).join(Post, Comment.post_id == Post.id).where(
        scope, Comment.author_id == who.id, Comment.status.in_(("shown", "held"))).order_by(Comment.id.desc()).limit(MOST + 1)))
    going = {p.id for p in out.posts}
    changes = db.scalars(select(TagChange).join(Post, TagChange.post_id == Post.id).where(
        scope, TagChange.user_id == who.id, Post.status != "removed").order_by(TagChange.id.desc()).limit(MOST + 1))
    out.tag_changes = [c for c in changes if c.post_id not in going and (c.added or c.removed or c.note.startswith("rating:"))]
    pages = db.execute(select(TagWiki.booru_id, TagWiki.name, func.max(TagWiki.id)).where(
        TagWiki.booru_id == booru.id if booru is not None else TagWiki.booru_id.in_(select(Booru.id).where(Booru.local)))
        .group_by(TagWiki.booru_id, TagWiki.name)).all()
    for booru_id, name, last in pages:
        latest = db.get(TagWiki, last)
        if latest.user_id != who.id:
            continue
        earlier = db.scalar(select(TagWiki).where(TagWiki.booru_id == booru_id, TagWiki.name == name, TagWiki.user_id != who.id,
                                                  TagWiki.id < last).order_by(TagWiki.id.desc()).limit(1))
        out.wiki.append((db.get(Booru, booru_id), name, earlier))
    out.pools = list(db.scalars(select(Pool).where(Pool.user_id == who.id, Pool.booru_id == booru.id if booru is not None
                                                   else Pool.booru_id.in_(select(Booru.id).where(Booru.local)))))
    out.votes = db.scalar(select(func.count()).select_from(Vote).join(Post, Vote.post_id == Post.id)
                          .where(scope, Vote.user_id == who.id)) or 0
    out.votes += db.scalar(select(func.count()).select_from(CommentVote).join(Comment, CommentVote.comment_id == Comment.id)
                           .join(Post, Comment.post_id == Post.id).where(scope, CommentVote.user_id == who.id)) or 0
    out.flags = db.scalar(select(func.count()).select_from(Flag).join(Post, Flag.post_id == Post.id)
                          .where(scope, Flag.user_id == who.id, Flag.open)) or 0
    out.suggestions = suggestions.left_by(db, who, booru)
    out.more = len(out.posts) > MOST or len(out.comments) > MOST or len(out.tag_changes) > MOST
    out.posts, out.comments, out.tag_changes = out.posts[:MOST], out.comments[:MOST], out.tag_changes[:MOST]
    return out


def carry_out(db: Session, user: User, who: User, booru: Booru | None, reason: str = "", ban_files: bool = False,
              stop_them: bool = True) -> Plan:
    """Do what plan() showed. `stop_them`: suspend them (an admin) or ban them from the booru (a moderator)."""
    done = plan(db, user, who, booru)
    reason = (reason or "").strip()[:300] or "Cleaned up after."
    for post in done.posts:
        posts.remove(db, user, post, reason, "booru" if ban_files else "", quiet=True, tell=False)
    for comment in done.comments:
        comments.remove(db, user, comment, quiet=True)
    for change in done.tag_changes:                                 # newest first, so each goes back over the next
        post = change.post
        if post.status == "removed":
            continue
        rating = None
        if change.note.startswith("rating:") and "→" in change.note:
            before, after = (r.strip() for r in change.note[len("rating:"):].split("→", 1))
            rating = before if post.rating == after else None
        try:
            posts.apply(db, user, post, {n: None for n in change.removed.split()}, change.added.split(), rating=rating, dnp=False)
        except ServiceError:
            pass                                                    # e.g. a tag that's since been forbidden
    for target, name, earlier in done.wiki:
        db.add(TagWiki(booru_id=target.id, name=name, text=earlier.text if earlier else "", user_id=user.id,
                       note=f"put back what was there before {who.handle}"))
    for pool in done.pools:
        pools.delete_pool(db, user, pool)
    their_votes = select(Vote.post_id).join(Post, Vote.post_id == Post.id).where(_in_scope(booru), Vote.user_id == who.id)
    for vote in db.scalars(select(Vote).where(Vote.user_id == who.id, Vote.post_id.in_(their_votes))).all():
        post = db.get(Post, vote.post_id)
        post.score -= vote.value
        if vote.value == 1:
            post.up_votes = max(post.up_votes - 1, 0)
        else:
            post.down_votes = max(post.down_votes - 1, 0)
        db.delete(vote)
    on_comments = (select(CommentVote, Comment).join(Comment, CommentVote.comment_id == Comment.id)
                   .join(Post, Comment.post_id == Post.id).where(_in_scope(booru), CommentVote.user_id == who.id))
    for vote, comment in db.execute(on_comments).all():
        if vote.value == 1:
            comment.up_votes = max(comment.up_votes - 1, 0)
        else:
            comment.down_votes = max(comment.down_votes - 1, 0)
        db.delete(vote)
    db.execute(delete(Flag).where(Flag.user_id == who.id, Flag.open, Flag.post_id.in_(select(Post.id).where(_in_scope(booru))))
               .execution_options(synchronize_session=False))
    suggestions.clean_up(db, user, who, booru)
    said = [f"{n} {what}" for n, what in ((len(done.posts), "posts"), (len(done.comments), "comments"),
                                         (len(done.tag_changes), "tag changes undone"), (len(done.wiki), "wiki pages put back"),
                                         (len(done.pools), "pools"), (done.votes, "votes"), (done.flags, "flags"),
                                         (done.suggestions, "suggestions, or comments and votes on them")) if n]
    boorus.log(db, booru, user, f"cleaned up after {who.handle}: " + (", ".join(said) or "nothing to remove")
               + (f" ({reason})" if reason != "Cleaned up after." else ""))
    db.commit()
    if stop_them:
        if booru is None:
            if not who.suspended:
                accounts.suspend(db, user, who, True)
        elif boorus.role(db, booru, who) != "banned":
            boorus.set_role(db, user, booru, who, "banned")
    return done
