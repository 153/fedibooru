"""What's in the database. Times are UTC without a timezone."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from sqlalchemy import ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class KeyValue(Base):
    __tablename__ = "key_values"
    key: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("username", "domain"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String)
    domain: Mapped[str]
    local: Mapped[bool]
    ap_id: Mapped[str] = mapped_column(unique=True)
    url: Mapped[str | None]
    inbox: Mapped[str | None]
    shared_inbox: Mapped[str | None]
    public_key_pem: Mapped[str | None] = mapped_column(Text)
    private_key_pem: Mapped[str | None] = mapped_column(Text)
    display_name: Mapped[str | None]
    bio: Mapped[str] = mapped_column(Text, default="")
    is_bot: Mapped[bool] = mapped_column(default=False)
    is_admin: Mapped[bool] = mapped_column(default=False)
    suspended_flag: Mapped[bool] = mapped_column("suspended", default=False)   # see .suspended
    deleted: Mapped[bool] = mapped_column(default=False)
    password_hash: Mapped[str | None]
    session_version: Mapped[int] = mapped_column(default=0)
    show_rating: Mapped[str] = mapped_column(default="safe")       # the highest rating they've chosen to see
    hidden_tags: Mapped[str] = mapped_column(Text, default="")
    theme: Mapped[str] = mapped_column(default="", server_default="")          # "": not chosen
    accent: Mapped[str] = mapped_column(default="", server_default="")         # six hex digits, or "": the theme's
    own_look: Mapped[bool] = mapped_column(default=False, server_default="0")  # leave out boorus' colours and CSS
    api_key_hash: Mapped[str | None]                               # SHA-256 of their key for booru apps, if they made one
    invite_id: Mapped[int | None] = mapped_column(ForeignKey("invites.id", use_alter=True), index=True)   # how they joined
    suspended_until: Mapped[datetime | None]                       # a suspension that ends by itself
    avatar: Mapped[str | None]                                     # here, a picture's name; elsewhere, its address
    banner: Mapped[str | None]                                     # the wide picture at the top of their page
    links: Mapped[str] = mapped_column(Text, default="", server_default="")        # JSON: [[label, value], ...]
    page_accent: Mapped[str] = mapped_column(default="", server_default="")        # their page's colour
    page_css: Mapped[str] = mapped_column(Text, default="", server_default="")     # their page's own styles
    showcase: Mapped[str] = mapped_column(Text, default="", server_default="")     # post ids, in order
    show_favourites: Mapped[bool] = mapped_column(default=True, server_default="1")
    messages_from: Mapped[str] = mapped_column(default="everyone", server_default="everyone")   # everyone, local, nobody
    signup_address: Mapped[str | None]                             # kept for a while: see addresses.py
    last_address: Mapped[str | None]
    address_seen_at: Mapped[datetime | None]
    fetched_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    @property
    def handle(self) -> str:
        return self.username if self.local else f"{self.username}@{self.domain}"

    @property
    def avatar_src(self) -> str | None:
        return (f"/logo/{self.avatar}" if self.local else self.avatar) if self.avatar else None

    @property
    def banner_src(self) -> str | None:
        return (f"/logo/{self.banner}" if self.local else self.banner) if self.banner else None

    @property
    def link_list(self) -> list[tuple[str, str]]:
        import json
        try:
            return [(str(a), str(b)) for a, b in json.loads(self.links or "[]")][:4]
        except (ValueError, TypeError):
            return []

    @property
    def page_css_version(self) -> str:
        return hashlib.sha256(self.page_css.encode()).hexdigest()[:10]

    @property
    def suspended(self) -> bool:
        """Suspended now: a suspension with an end is over once it's passed."""
        return self.suspended_flag and (self.suspended_until is None or self.suspended_until > utcnow())

    @suspended.setter
    def suspended(self, value: bool) -> None:
        self.suspended_flag = bool(value)
        if not value:
            self.suspended_until = None


class Booru(Base):
    __tablename__ = "boorus"
    __table_args__ = (UniqueConstraint("name", "domain"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    domain: Mapped[str]
    local: Mapped[bool]
    ap_id: Mapped[str] = mapped_column(unique=True)
    url: Mapped[str | None]
    inbox: Mapped[str | None]
    shared_inbox: Mapped[str | None]
    followers_url: Mapped[str | None]
    posts_url: Mapped[str | None]
    public_key_pem: Mapped[str | None] = mapped_column(Text)
    private_key_pem: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str]
    description: Mapped[str] = mapped_column(Text, default="")
    rules: Mapped[str] = mapped_column(Text, default="")
    turn_down_reasons: Mapped[str] = mapped_column(Text, default="", server_default="")    # one a line; empty: the usual ones
    accent: Mapped[str] = mapped_column(default="")
    css: Mapped[str] = mapped_column(Text, default="", server_default="")   # its moderators' own styles; not federated
    logo: Mapped[str | None]                                       # here: a file's name. Elsewhere: an address
    max_rating: Mapped[str] = mapped_column(default="safe")
    upload_policy: Mapped[str] = mapped_column(default="review")   # anyone, review, approved
    comment_policy: Mapped[str] = mapped_column(default="anyone")  # anyone, boorus, nobody
    remote_votes: Mapped[bool] = mapped_column(default=True, server_default="1")   # counts votes from other servers
    posts_per_page: Mapped[int | None]                             # None: the server's
    # switches for a flood of spam; moderators aren't stopped by them
    uploads_paused: Mapped[bool] = mapped_column(default=False, server_default="0")     # uploads and tag changes
    comments_paused: Mapped[bool] = mapped_column(default=False, server_default="0")
    hold_all: Mapped[bool] = mapped_column(default=False, server_default="0")           # everything waits for a moderator
    notice: Mapped[str] = mapped_column(Text, default="", server_default="")            # shown on its pages
    blocked_words: Mapped[str] = mapped_column(Text, default="", server_default="")     # one a line: see filters.py
    blocked_servers: Mapped[str] = mapped_column(Text, default="", server_default="")   # one a line: can't take part
    min_width: Mapped[int] = mapped_column(default=0, server_default="0")               # for uploads: 0, no rule
    min_height: Mapped[int] = mapped_column(default=0, server_default="0")
    min_tags: Mapped[int] = mapped_column(default=0, server_default="0")
    need_source: Mapped[bool] = mapped_column(default=False, server_default="0")
    flags_to_hide: Mapped[int] = mapped_column(default=0, server_default="0")           # 0: flags never hide a post

    @property
    def page_size(self) -> int:
        from .config import settings
        return self.posts_per_page or settings.posts_per_page
    max_file_bytes: Mapped[int | None]
    listed: Mapped[bool] = mapped_column(default=True)
    deleted: Mapped[bool] = mapped_column(default=False)
    last_number: Mapped[int] = mapped_column(default=0)
    post_count: Mapped[int] = mapped_column(default=0)
    backfill_page: Mapped[int | None]                              # the next page of older posts to copy
    fetched_at: Mapped[datetime | None]                            # its details
    synced_at: Mapped[datetime | None]                             # its newest posts
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    @property
    def handle(self) -> str:
        return self.name if self.local else f"{self.name}@{self.domain}"

    @property
    def address(self) -> str:
        return f"!{self.name}@{self.domain}"

    @property
    def path(self) -> str:
        return f"/b/{self.handle}"

    @property
    def css_version(self) -> str:
        """Changes when the CSS does, so that browsers fetch it again."""
        return hashlib.sha256(self.css.encode()).hexdigest()[:10]

    @property
    def catalog(self) -> str:
        """Its posts, and where searches go. The booru's own address is its front page."""
        return f"/b/{self.handle}/posts"

    @property
    def logo_src(self) -> str | None:
        return f"/logo/{self.logo}" if self.local and self.logo else self.logo


class Follow(Base):
    __tablename__ = "follows"
    __table_args__ = (UniqueConstraint("user_id", "booru_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    booru_id: Mapped[int] = mapped_column(ForeignKey("boorus.id"), index=True)
    accepted: Mapped[bool]
    activity_id: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    user: Mapped[User] = relationship()
    booru: Mapped[Booru] = relationship()


class Role(Base):
    """moderator, approved or banned. Only for boorus here."""
    __tablename__ = "roles"
    __table_args__ = (UniqueConstraint("user_id", "booru_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    booru_id: Mapped[int] = mapped_column(ForeignKey("boorus.id"), index=True)
    role: Mapped[str]
    until: Mapped[datetime | None]                 # when a ban ends by itself
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    user: Mapped[User] = relationship()

    @property
    def over(self) -> bool:
        return self.until is not None and self.until <= utcnow()


class Post(Base):
    __tablename__ = "posts"
    __table_args__ = (UniqueConstraint("booru_id", "number"), Index("ix_posts_booru", "booru_id", "status", "sort"),
                      Index("ix_posts_sort", "status", "sort"))
    id: Mapped[int] = mapped_column(primary_key=True)
    booru_id: Mapped[int] = mapped_column(ForeignKey("boorus.id"))
    number: Mapped[int]                                            # within the booru, the same on every server
    ap_id: Mapped[str] = mapped_column(unique=True)
    uploader_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True)
    status: Mapped[str]                                            # live, held, removed
    reason: Mapped[str] = mapped_column(default="")                # why it was removed
    taken_down: Mapped[bool] = mapped_column(default=False, server_default="0")   # by a moderator, and it counts: see boorus.standing
    sha256: Mapped[str] = mapped_column(index=True)
    md5: Mapped[str | None] = mapped_column(index=True)            # what other booru software knows files by
    ext: Mapped[str]
    media_type: Mapped[str]
    size: Mapped[int]
    width: Mapped[int]
    height: Mapped[int]
    file_url: Mapped[str | None]                                   # for posts elsewhere
    thumb_url: Mapped[str | None]
    rating: Mapped[str]
    source: Mapped[str] = mapped_column(Text, default="")
    description: Mapped[str] = mapped_column(Text, default="")
    tags_locked: Mapped[bool] = mapped_column(default=False)
    hidden: Mapped[bool] = mapped_column(default=False, server_default="0")   # by flags, until a moderator looks
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("posts.id"), index=True)   # another post in the booru
    look: Mapped[int | None]          # what the picture looks like, as 64 bits; close numbers, alike pictures. See alike.py
    score: Mapped[int] = mapped_column(default=0)                  # up votes less down votes
    up_votes: Mapped[int] = mapped_column(default=0, server_default="0")
    down_votes: Mapped[int] = mapped_column(default=0, server_default="0")
    fav_count: Mapped[int] = mapped_column(default=0, server_default="0")
    sort: Mapped[int]                                              # published_at in microseconds
    published_at: Mapped[datetime]
    updated_at: Mapped[datetime]
    fetched_at: Mapped[datetime | None]
    booru: Mapped[Booru] = relationship()
    uploader: Mapped[User | None] = relationship()

    @property
    def path(self) -> str:
        return f"{self.booru.path}/{self.number}"

    @property
    def file_src(self) -> str:
        return f"/file/{self.sha256}.{self.ext}" if self.booru.local else (self.file_url or "")

    @property
    def thumb_src(self) -> str:
        return f"/thumb/{self.id}"

    @property
    def kind(self) -> str:
        """picture, video or sound"""
        return {"video": "video", "audio": "sound"}.get(self.media_type.split("/")[0], "picture")

    @property
    def thumb_key(self) -> str:
        """The thumbnail's name on disk. Another server's word for what a picture is can't name one of ours."""
        return self.sha256 if self.booru.local else hashlib.sha256(self.ap_id.encode()).hexdigest()


class Tag(Base):
    """Each booru has its own."""
    __tablename__ = "tags"
    __table_args__ = (UniqueConstraint("booru_id", "name"), Index("ix_tags_name", "name"),
                      Index("ix_tags_count", "booru_id", "count"))
    id: Mapped[int] = mapped_column(primary_key=True)
    booru_id: Mapped[int] = mapped_column(ForeignKey("boorus.id"))
    name: Mapped[str]
    type: Mapped[str] = mapped_column(default="general")
    count: Mapped[int] = mapped_column(default=0)                  # live posts


class PostTag(Base):
    __tablename__ = "post_tags"
    __table_args__ = (Index("ix_post_tags_tag", "tag_id", "sort", "post_id"), {"sqlite_with_rowid": False})
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id"), primary_key=True)
    tag_id: Mapped[int] = mapped_column(ForeignKey("tags.id"), primary_key=True)
    sort: Mapped[int]                                              # the post's, so that a tag's newest come first fast


class TagAlias(Base):
    """In a booru here, `old_name` is always written as `new_name`."""
    __tablename__ = "tag_aliases"
    __table_args__ = (UniqueConstraint("booru_id", "old_name"), Index("ix_tag_aliases_new", "booru_id", "new_name"))
    id: Mapped[int] = mapped_column(primary_key=True)
    booru_id: Mapped[int] = mapped_column(ForeignKey("boorus.id"))
    old_name: Mapped[str]
    new_name: Mapped[str]
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    user: Mapped[User | None] = relationship()


class TagImplication(Base):
    """In a booru here, a post with `name` also gets `implies`."""
    __tablename__ = "tag_implications"
    __table_args__ = (UniqueConstraint("booru_id", "name", "implies"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    booru_id: Mapped[int] = mapped_column(ForeignKey("boorus.id"), index=True)
    name: Mapped[str]
    implies: Mapped[str]
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    user: Mapped[User | None] = relationship()


class TagSuggestion(Base):
    """An alias or implication that a member asks for, with a reason. A moderator decides: see suggestions.py."""
    __tablename__ = "tag_suggestions"
    __table_args__ = (Index("ix_tag_suggestions_booru", "booru_id", "status"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    booru_id: Mapped[int] = mapped_column(ForeignKey("boorus.id"))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str]                                              # alias, implication
    first: Mapped[str]
    second: Mapped[str]
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(default="open")            # open, approved, declined, withdrawn
    note: Mapped[str] = mapped_column(Text, default="")            # the moderator's reason
    decided_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    booru: Mapped[Booru] = relationship()
    user: Mapped[User | None] = relationship(foreign_keys=[user_id])
    decided_by: Mapped[User | None] = relationship(foreign_keys=[decided_by_id])

    @property
    def path(self) -> str:
        return f"{self.booru.path}/suggestions/{self.id}"


class SuggestionVote(Base):
    """For (1) or against (-1). It advises the moderators, and decides nothing by itself."""
    __tablename__ = "suggestion_votes"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    suggestion_id: Mapped[int] = mapped_column(ForeignKey("tag_suggestions.id"), primary_key=True, index=True)
    value: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class SuggestionComment(Base):
    __tablename__ = "suggestion_comments"
    id: Mapped[int] = mapped_column(primary_key=True)
    suggestion_id: Mapped[int] = mapped_column(ForeignKey("tag_suggestions.id"), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True)
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    user: Mapped[User | None] = relationship()


class Pool(Base):
    """An ordered set of posts in a booru here, such as a comic's pages."""
    __tablename__ = "pools"
    id: Mapped[int] = mapped_column(primary_key=True)
    booru_id: Mapped[int] = mapped_column(ForeignKey("boorus.id"), index=True)
    name: Mapped[str]
    description: Mapped[str] = mapped_column(Text, default="")
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)
    booru: Mapped[Booru] = relationship()
    user: Mapped[User | None] = relationship()

    @property
    def path(self) -> str:
        return f"{self.booru.path}/pools/{self.id}"


class PoolPost(Base):
    __tablename__ = "pool_posts"
    __table_args__ = (Index("ix_pool_posts_post", "post_id"),)
    pool_id: Mapped[int] = mapped_column(ForeignKey("pools.id"), primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id"), primary_key=True)
    position: Mapped[int]


class TagWiki(Base):
    """One version of the wiki page about a tag in a booru here. The newest is the page."""
    __tablename__ = "tag_wiki"
    __table_args__ = (Index("ix_tag_wiki_name", "booru_id", "name", "id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    booru_id: Mapped[int] = mapped_column(ForeignKey("boorus.id"))
    name: Mapped[str]
    text: Mapped[str] = mapped_column(Text, default="")
    note: Mapped[str] = mapped_column(default="")                  # what changed, in the editor's words
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    user: Mapped[User | None] = relationship()


class TagChange(Base):
    """One entry in a post's history. Only for boorus here."""
    __tablename__ = "tag_changes"
    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id"), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True)
    added: Mapped[str] = mapped_column(Text, default="")
    removed: Mapped[str] = mapped_column(Text, default="")
    note: Mapped[str] = mapped_column(Text, default="")            # changes to the rating, source or description
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    post: Mapped[Post] = relationship()
    user: Mapped[User | None] = relationship()


class Proposal(Base):
    """An upload or a change of tags, from someone on one server to a booru on another. Both servers keep one."""
    __tablename__ = "proposals"
    id: Mapped[int] = mapped_column(primary_key=True)
    ap_id: Mapped[str] = mapped_column(unique=True)                # the Offer's
    kind: Mapped[str]                                              # upload or tags
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    booru_id: Mapped[int] = mapped_column(ForeignKey("boorus.id"), index=True)
    post_id: Mapped[int | None] = mapped_column(ForeignKey("posts.id"), index=True)
    status: Mapped[str] = mapped_column(index=True)                # sending, fetching, held, accepted, refused, unanswered
    body: Mapped[str] = mapped_column(Text)                        # the offered object, as JSON
    file: Mapped[str | None]                                       # the picture, while it's on its way
    note: Mapped[str] = mapped_column(Text, default="")
    answer: Mapped[str | None] = mapped_column(Text)
    tries: Mapped[int] = mapped_column(default=0)
    next_at: Mapped[datetime] = mapped_column(default=utcnow)      # when to fetch, or to send again
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    author: Mapped[User] = relationship()
    booru: Mapped[Booru] = relationship()
    post: Mapped[Post | None] = relationship()


FOLD_AT = -3                       # a comment with this score or less is folded away


class Comment(Base):
    __tablename__ = "comments"
    id: Mapped[int] = mapped_column(primary_key=True)
    ap_id: Mapped[str] = mapped_column(unique=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id"), index=True)
    author_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True)
    text: Mapped[str] = mapped_column(Text)
    reply_to: Mapped[str | None]                                   # the ap_id of the comment it answers
    status: Mapped[str]                                            # shown, held, sending, refused, removed
    published_at: Mapped[datetime] = mapped_column(default=utcnow)
    up_votes: Mapped[int] = mapped_column(default=0, server_default="0")
    down_votes: Mapped[int] = mapped_column(default=0, server_default="0")
    post: Mapped[Post] = relationship()
    author: Mapped[User | None] = relationship()

    @property
    def score(self) -> int:
        return self.up_votes - self.down_votes

    @property
    def folded(self) -> bool:
        """Voted down so far that it's closed until someone opens it."""
        return self.score <= FOLD_AT


class CommentVote(Base):
    """Up (1) or down (-1) on a comment. As with posts, votes are kept where they're cast and in the booru's home."""
    __tablename__ = "comment_votes"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    comment_id: Mapped[int] = mapped_column(ForeignKey("comments.id"), primary_key=True, index=True)
    value: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Favourite(Base):
    __tablename__ = "favourites"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id"), primary_key=True, index=True)
    activity_id: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Vote(Base):
    """Up (1) or down (-1), by someone here, on a post in a booru here."""
    __tablename__ = "votes"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id"), primary_key=True, index=True)
    value: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)  # when it was last changed: an older vote can't undo it


class Flag(Base):
    """Someone asking, in the open and with a reason, for a post to be removed. A moderator removes it or keeps it."""
    __tablename__ = "flags"
    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    reason: Mapped[str] = mapped_column(Text)
    open: Mapped[bool] = mapped_column(default=True, index=True)
    outcome: Mapped[str | None]                                    # "removed" or "kept"
    resolver_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    resolved_at: Mapped[datetime | None]
    post: Mapped[Post] = relationship()
    user: Mapped[User] = relationship(foreign_keys=[user_id])
    resolver: Mapped[User | None] = relationship(foreign_keys=[resolver_id])


class Report(Base):
    __tablename__ = "reports"
    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id"), index=True)
    comment_id: Mapped[int | None] = mapped_column(ForeignKey("comments.id"))
    reporter_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    kind: Mapped[str]
    text: Mapped[str] = mapped_column(Text, default="")
    open: Mapped[bool] = mapped_column(default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    post: Mapped[Post] = relationship()
    comment: Mapped[Comment | None] = relationship()
    reporter: Mapped[User | None] = relationship()


class BannedFile(Base):
    """A picture that can't be posted again: in one booru, or without one, anywhere on this server."""
    __tablename__ = "banned_files"
    id: Mapped[int] = mapped_column(primary_key=True)
    sha256: Mapped[str] = mapped_column(index=True)
    booru_id: Mapped[int | None] = mapped_column(ForeignKey("boorus.id"))
    reason: Mapped[str] = mapped_column(Text, default="", server_default="")
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))      # who banned it
    post_id: Mapped[int | None] = mapped_column(ForeignKey("posts.id"))      # the removed post it was in, if any
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    user: Mapped[User | None] = relationship()
    booru: Mapped[Booru | None] = relationship()
    post: Mapped[Post | None] = relationship()


class Invite(Base):
    """A link to make an account with while sign-ups are closed."""
    __tablename__ = "invites"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(unique=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    max_uses: Mapped[int] = mapped_column(default=1)
    used: Mapped[int] = mapped_column(default=0)
    revoked: Mapped[bool] = mapped_column(default=False)
    expires_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    user: Mapped[User] = relationship(foreign_keys=[user_id])

    @property
    def path(self) -> str:
        return f"/register?invite={self.code}"


class Message(Base):
    """A direct message, as one person here has it: sent by them, or to them. A message to several people here is
    kept once for each."""
    __tablename__ = "messages"
    __table_args__ = (UniqueConstraint("ap_id", "recipient_id"), Index("ix_messages_pair", "recipient_id", "sender_id", "id"))
    id: Mapped[int] = mapped_column(primary_key=True)
    ap_id: Mapped[str] = mapped_column(index=True)
    sender_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    recipient_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    text: Mapped[str] = mapped_column(Text)
    in_reply_to: Mapped[str | None]
    read_at: Mapped[datetime | None]
    sender_gone: Mapped[bool] = mapped_column(default=False)      # the sender took it out of their list
    recipient_gone: Mapped[bool] = mapped_column(default=False)
    reported: Mapped[str | None] = mapped_column(Text)            # why the recipient showed it to the admins
    reported_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    sender: Mapped[User] = relationship(foreign_keys=[sender_id])
    recipient: Mapped[User] = relationship(foreign_keys=[recipient_id])


class PersonBlock(Base):
    """Someone a person here doesn't want messages from."""
    __tablename__ = "person_blocks"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    blocked_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    blocked: Mapped[User] = relationship(foreign_keys=[blocked_id])


class Artist(Base):
    """Someone whose work is posted here: one page for the whole server, found through artist tags in any booru here.
    See artists.py."""
    __tablename__ = "artists"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(unique=True)
    about: Mapped[str] = mapped_column(Text, default="")
    links: Mapped[str] = mapped_column(Text, default="")              # JSON: [[label, address], ...]
    account: Mapped[str] = mapped_column(default="")                  # their fediverse address, name@server
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))    # who claimed it, once admins agreed
    locked: Mapped[bool] = mapped_column(default=False)
    dnp: Mapped[bool] = mapped_column(default=False)                  # their work isn't to be posted here
    dnp_reason: Mapped[str] = mapped_column(default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)
    user: Mapped[User | None] = relationship()
    names: Mapped[list[ArtistName]] = relationship(back_populates="artist", cascade="all, delete-orphan",
                                                   order_by="ArtistName.id")

    @property
    def other_names(self) -> list[str]:
        return [n.name for n in self.names if n.name != self.name]

    @property
    def link_list(self) -> list[tuple[str, str]]:
        import json
        try:
            return [(str(a), str(b)) for a, b in json.loads(self.links or "[]")][:8]
        except (ValueError, TypeError):
            return []


class ArtistName(Base):
    """Each name an artist goes by, their own among them. A name belongs to one artist."""
    __tablename__ = "artist_names"
    id: Mapped[int] = mapped_column(primary_key=True)
    artist_id: Mapped[int] = mapped_column(ForeignKey("artists.id"), index=True)
    name: Mapped[str] = mapped_column(unique=True)
    artist: Mapped[Artist] = relationship(back_populates="names")


class ArtistUnlink(Base):
    """A booru whose tag of that name is someone else."""
    __tablename__ = "artist_unlinks"
    artist_id: Mapped[int] = mapped_column(ForeignKey("artists.id"), primary_key=True)
    booru_id: Mapped[int] = mapped_column(ForeignKey("boorus.id"), primary_key=True)
    booru: Mapped[Booru] = relationship()


class ArtistVersion(Base):
    """One version of an artist's page. The newest is what the page shows."""
    __tablename__ = "artist_versions"
    __table_args__ = (Index("ix_artist_versions", "artist_id", "id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    artist_id: Mapped[int] = mapped_column(ForeignKey("artists.id"))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str]
    other_names: Mapped[str] = mapped_column(Text, default="")        # space-separated
    about: Mapped[str] = mapped_column(Text, default="")
    links: Mapped[str] = mapped_column(Text, default="")
    account: Mapped[str] = mapped_column(default="")
    note: Mapped[str] = mapped_column(default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    user: Mapped[User | None] = relationship()


class ArtistClaim(Base):
    """Someone here saying an artist's page is theirs. Admins decide."""
    __tablename__ = "artist_claims"
    id: Mapped[int] = mapped_column(primary_key=True)
    artist_id: Mapped[int] = mapped_column(ForeignKey("artists.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    text: Mapped[str] = mapped_column(Text, default="")               # how admins can tell
    status: Mapped[str] = mapped_column(default="open")               # open, approved, declined
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    artist: Mapped[Artist] = relationship()
    user: Mapped[User] = relationship()


class ModNote(Base):
    """What moderators want each other to know about someone. In a booru, for its moderators; without one, for admins."""
    __tablename__ = "mod_notes"
    id: Mapped[int] = mapped_column(primary_key=True)
    booru_id: Mapped[int | None] = mapped_column(ForeignKey("boorus.id"), index=True)
    about_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    author_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    author: Mapped[User | None] = relationship(foreign_keys=[author_id])


class BlockedNetwork(Base):
    """A network that can't sign up: see addresses.py."""
    __tablename__ = "blocked_networks"
    network: Mapped[str] = mapped_column(primary_key=True)        # like 203.0.113.0/24
    note: Mapped[str] = mapped_column(Text, default="")            # only admins see it
    until: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class BlockedServer(Base):
    """A server that's blocked, or limited: see ap/remote.is_limited."""
    __tablename__ = "blocked_servers"
    domain: Mapped[str] = mapped_column(primary_key=True)
    level: Mapped[str] = mapped_column(default="block", server_default="block")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class LogEntry(Base):
    """What moderators and admins did. Anyone can read it."""
    __tablename__ = "log"
    id: Mapped[int] = mapped_column(primary_key=True)
    booru_id: Mapped[int | None] = mapped_column(ForeignKey("boorus.id"), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    action: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    user: Mapped[User | None] = relationship()
    booru: Mapped[Booru | None] = relationship()


class Delivery(Base):
    __tablename__ = "deliveries"
    __table_args__ = (Index("ix_deliveries_due", "status", "next_attempt_at"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    inbox: Mapped[str]
    payload: Mapped[str] = mapped_column(Text)
    signer: Mapped[str]
    status: Mapped[str] = mapped_column(default="pending")         # pending, done, failed
    attempts: Mapped[int] = mapped_column(default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    next_attempt_at: Mapped[datetime] = mapped_column(default=utcnow)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Notice(Base):
    """Word from a booru's moderators to someone here: their post was turned down or removed, and why (which moderator
    isn't said), or what became of the alias or implication they suggested."""
    __tablename__ = "notices"
    __table_args__ = (Index("ix_notices_user", "user_id", "id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    booru_id: Mapped[int | None] = mapped_column(ForeignKey("boorus.id"))
    kind: Mapped[str]                                              # turned_down, removed, suggestion_approved, suggestion_declined
    post_number: Mapped[int | None]
    suggestion_id: Mapped[int | None] = mapped_column(ForeignKey("tag_suggestions.id"))
    reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    read_at: Mapped[datetime | None]
    suggestion: Mapped[TagSuggestion | None] = relationship()
    booru: Mapped[Booru | None] = relationship()


class LookAlike(Base):
    """Two posts in a booru whose pictures look alike: copies, or nearly. `a` is the older."""
    __tablename__ = "look_alikes"
    __table_args__ = (UniqueConstraint("a_id", "b_id"), Index("ix_look_alikes_booru", "booru_id", "dismissed", "distance"),
                      Index("ix_look_alikes_b", "b_id"))
    id: Mapped[int] = mapped_column(primary_key=True)
    booru_id: Mapped[int] = mapped_column(ForeignKey("boorus.id"))
    a_id: Mapped[int] = mapped_column(ForeignKey("posts.id"))
    b_id: Mapped[int] = mapped_column(ForeignKey("posts.id"))
    distance: Mapped[int]                                          # bits that differ, of 64: 0 is the same to the eye
    dismissed: Mapped[bool] = mapped_column(default=False)         # a moderator said they aren't copies
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
