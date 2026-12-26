"""The SQLite database.

Schema changes: raise SCHEMA_VERSION and add a function to MIGRATIONS that takes a connection
from the version before to the new one. A database is copied before it's upgraded.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator

from sqlalchemy import create_engine, event, inspect
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import settings

log = logging.getLogger("fedibooru")

SCHEMA_VERSION = 20


def _aliases_and_implications(conn) -> None:
    from .models import TagAlias, TagImplication
    Base.metadata.create_all(conn, tables=[TagAlias.__table__, TagImplication.__table__])


def _booru_css(conn) -> None:
    conn.exec_driver_sql("ALTER TABLE boorus ADD COLUMN css TEXT NOT NULL DEFAULT ''")


def _people_s_looks(conn) -> None:
    conn.exec_driver_sql("ALTER TABLE users ADD COLUMN theme VARCHAR NOT NULL DEFAULT ''")
    conn.exec_driver_sql("ALTER TABLE users ADD COLUMN accent VARCHAR NOT NULL DEFAULT ''")
    conn.exec_driver_sql("ALTER TABLE users ADD COLUMN own_look BOOLEAN NOT NULL DEFAULT 0")


def _tag_wiki(conn) -> None:
    from .models import TagWiki
    Base.metadata.create_all(conn, tables=[TagWiki.__table__])


def _pools_parents_and_api(conn) -> None:
    from .models import Pool, PoolPost
    Base.metadata.create_all(conn, tables=[Pool.__table__, PoolPost.__table__])
    conn.exec_driver_sql("ALTER TABLE posts ADD COLUMN parent_id INTEGER REFERENCES posts(id)")
    conn.exec_driver_sql("CREATE INDEX ix_posts_parent_id ON posts (parent_id)")
    conn.exec_driver_sql("ALTER TABLE posts ADD COLUMN md5 VARCHAR")             # filled in as booru apps ask
    conn.exec_driver_sql("CREATE INDEX ix_posts_md5 ON posts (md5)")
    conn.exec_driver_sql("ALTER TABLE users ADD COLUMN api_key_hash VARCHAR")


def _votes_and_flags(conn) -> None:
    """Until now a post's score was its favourites. Each favourite by someone here, on a booru here, becomes an up vote,
    so scores stay as they were."""
    from .models import Flag, Vote
    Base.metadata.create_all(conn, tables=[Vote.__table__, Flag.__table__])
    for column in ("up_votes", "down_votes", "fav_count"):
        conn.exec_driver_sql(f"ALTER TABLE posts ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
    conn.exec_driver_sql("UPDATE posts SET fav_count = score")
    conn.exec_driver_sql("""INSERT INTO votes (user_id, post_id, value, created_at)
        SELECT f.user_id, f.post_id, 1, f.created_at FROM favourites f JOIN posts p ON p.id = f.post_id
        JOIN boorus b ON b.id = p.booru_id JOIN users u ON u.id = f.user_id WHERE b.local AND u.local""")
    conn.exec_driver_sql("""UPDATE posts SET up_votes = (SELECT count(*) FROM votes v WHERE v.post_id = posts.id)
        WHERE booru_id IN (SELECT id FROM boorus WHERE local)""")
    conn.exec_driver_sql("UPDATE posts SET score = up_votes WHERE booru_id IN (SELECT id FROM boorus WHERE local)")


def _remote_votes(conn) -> None:
    conn.exec_driver_sql("ALTER TABLE boorus ADD COLUMN remote_votes BOOLEAN NOT NULL DEFAULT 1")


def _booru_page_size(conn) -> None:
    conn.exec_driver_sql("ALTER TABLE boorus ADD COLUMN posts_per_page INTEGER")


def _booru_switches(conn) -> None:
    for column in ("uploads_paused", "comments_paused", "hold_all"):
        conn.exec_driver_sql(f"ALTER TABLE boorus ADD COLUMN {column} BOOLEAN NOT NULL DEFAULT 0")
    conn.exec_driver_sql("ALTER TABLE boorus ADD COLUMN notice TEXT NOT NULL DEFAULT ''")


def _filters_invites_and_bans(conn) -> None:
    from . import models  # noqa: F401
    conn.exec_driver_sql("ALTER TABLE boorus ADD COLUMN blocked_words TEXT NOT NULL DEFAULT ''")
    conn.exec_driver_sql("ALTER TABLE blocked_servers ADD COLUMN level VARCHAR NOT NULL DEFAULT 'block'")
    conn.exec_driver_sql("ALTER TABLE roles ADD COLUMN until DATETIME")
    conn.exec_driver_sql("ALTER TABLE users ADD COLUMN suspended_until DATETIME")
    Base.metadata.tables["invites"].create(conn)
    conn.exec_driver_sql("ALTER TABLE users ADD COLUMN invite_id INTEGER REFERENCES invites (id)")
    conn.exec_driver_sql("CREATE INDEX ix_users_invite_id ON users (invite_id)")
    conn.exec_driver_sql("ALTER TABLE banned_files ADD COLUMN reason TEXT NOT NULL DEFAULT ''")
    conn.exec_driver_sql("ALTER TABLE banned_files ADD COLUMN user_id INTEGER REFERENCES users (id)")
    conn.exec_driver_sql("ALTER TABLE banned_files ADD COLUMN post_id INTEGER REFERENCES posts (id)")


def _addresses(conn) -> None:
    from . import models  # noqa: F401
    for column, kind in (("signup_address", "VARCHAR"), ("last_address", "VARCHAR"), ("address_seen_at", "DATETIME")):
        conn.exec_driver_sql(f"ALTER TABLE users ADD COLUMN {column} {kind}")
    Base.metadata.tables["blocked_networks"].create(conn)


def _booru_moderation(conn) -> None:
    from . import models  # noqa: F401
    conn.exec_driver_sql("ALTER TABLE boorus ADD COLUMN blocked_servers TEXT NOT NULL DEFAULT ''")
    for column in ("min_width", "min_height", "min_tags", "flags_to_hide"):
        conn.exec_driver_sql(f"ALTER TABLE boorus ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
    conn.exec_driver_sql("ALTER TABLE boorus ADD COLUMN need_source BOOLEAN NOT NULL DEFAULT 0")
    conn.exec_driver_sql("ALTER TABLE posts ADD COLUMN hidden BOOLEAN NOT NULL DEFAULT 0")
    Base.metadata.tables["mod_notes"].create(conn)


def _profiles_and_messages(conn) -> None:
    from . import models  # noqa: F401
    for column, kind in (("avatar", "VARCHAR"), ("banner", "VARCHAR"), ("links", "TEXT NOT NULL DEFAULT ''"),
                         ("page_accent", "VARCHAR NOT NULL DEFAULT ''"), ("page_css", "TEXT NOT NULL DEFAULT ''"),
                         ("showcase", "TEXT NOT NULL DEFAULT ''"), ("show_favourites", "BOOLEAN NOT NULL DEFAULT 1"),
                         ("messages_from", "VARCHAR NOT NULL DEFAULT 'everyone'")):
        conn.exec_driver_sql(f"ALTER TABLE users ADD COLUMN {column} {kind}")
    for table in ("messages", "person_blocks"):
        Base.metadata.tables[table].create(conn)


def _artists(conn) -> None:
    from . import models  # noqa: F401
    for table in ("artists", "artist_names", "artist_unlinks", "artist_versions", "artist_claims"):
        Base.metadata.tables[table].create(conn)


def _notices_and_reasons(conn) -> None:
    from . import models  # noqa: F401
    conn.exec_driver_sql("ALTER TABLE boorus ADD COLUMN turn_down_reasons TEXT NOT NULL DEFAULT ''")
    Base.metadata.tables["notices"].create(conn)


def _look_alikes(conn) -> None:
    from . import models  # noqa: F401
    conn.exec_driver_sql("ALTER TABLE posts ADD COLUMN look INTEGER")
    Base.metadata.tables["look_alikes"].create(conn)


def _comment_votes(conn) -> None:
    from . import models  # noqa: F401
    for column in ("up_votes", "down_votes"):
        conn.exec_driver_sql(f"ALTER TABLE comments ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
    Base.metadata.tables["comment_votes"].create(conn)


def _tag_suggestions(conn) -> None:
    from . import models  # noqa: F401
    for table in ("tag_suggestions", "suggestion_votes", "suggestion_comments"):
        Base.metadata.tables[table].create(conn)
    if "suggestion_id" not in {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(notices)")}:   # step 16 may have
        conn.exec_driver_sql("ALTER TABLE notices ADD COLUMN suggestion_id INTEGER REFERENCES tag_suggestions (id)")


def _taken_down(conn) -> None:
    """Counts from now on: who removed earlier posts wasn't kept with them."""
    conn.exec_driver_sql("ALTER TABLE posts ADD COLUMN taken_down BOOLEAN NOT NULL DEFAULT 0")


MIGRATIONS: dict[int, Callable] = {2: _aliases_and_implications, 3: _booru_css, 4: _people_s_looks, 5: _tag_wiki,
                                   6: _pools_parents_and_api, 7: _votes_and_flags,
                                   8: _remote_votes, 9: _booru_page_size, 10: _booru_switches,
                                   11: _filters_invites_and_bans, 12: _addresses,
                                   13: _booru_moderation, 14: _profiles_and_messages,
                                   15: _artists, 16: _notices_and_reasons,
                                   17: _look_alikes, 18: _comment_votes, 19: _tag_suggestions,
                                   20: _taken_down}


class Base(DeclarativeBase):
    pass


# No limit on connections: one request may use two, so with a limit, enough requests at once could each
# hold one and wait forever for another. The number of request threads keeps it in bounds.
engine = create_engine(f"sqlite:///{settings.db}", connect_args={"check_same_thread": False, "timeout": 30},
                       max_overflow=-1)


@event.listens_for(engine, "connect")
def _pragmas(conn, _record):
    cur = conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA busy_timeout=30000")
    cur.close()


SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def backup() -> Path:
    target = Path(f"{settings.db}.backup-{datetime.now():%Y%m%d-%H%M%S}")
    src, dst = sqlite3.connect(settings.db), sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()
    return target


def init_db() -> None:
    from . import models  # noqa: F401  (register the tables)

    with engine.connect() as conn:
        version = conn.exec_driver_sql("PRAGMA user_version").scalar() or 0
        new = not inspect(conn).get_table_names()
        conn.rollback()
    if version > SCHEMA_VERSION:
        raise SystemExit("fedibooru: this database was used by a newer version of fedibooru. Upgrade fedibooru.")
    if new:
        Base.metadata.create_all(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql(f"PRAGMA user_version={SCHEMA_VERSION}")
        return
    if version < SCHEMA_VERSION:
        log.info("Copied the database to %s before upgrading it", backup())
        for step in range(version + 1, SCHEMA_VERSION + 1):
            with engine.begin() as conn:
                MIGRATIONS[step](conn)
                conn.exec_driver_sql(f"PRAGMA user_version={step}")


def get_db() -> Iterator[Session]:
    """FastAPI dependency: one session per request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
