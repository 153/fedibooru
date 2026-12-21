"""Background work: delivering messages, fetching offered pictures, copying older posts, tidying up."""

from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import httpx
from sqlalchemy import delete, select

from .. import posts, urls
from ..accounts import instance_keys
from ..config import settings
from ..db import SessionLocal
from ..models import Booru, Comment, Delivery, Proposal, User, utcnow
from . import CONTENT_TYPE, inbox, outbound, remote
from .remote import FetchError, client, find_actor, heard_from, is_blocked
from .signatures import sign_request

log = logging.getLogger("fedibooru.worker")

GIVE_UP_AFTER = timedelta(days=7)
MAX_RETRY_WAIT = 12 * 3600
FETCH_TRIES = 5
MAX_PAGES = 400                     # of older posts copied from one booru, with 50 on each


def _key_of(db, signer: str) -> str | None:
    if signer == urls.instance_actor():
        return instance_keys(db)[0]
    actor = find_actor(db, signer)
    return actor.private_key_pem if actor else None


def _send(delivery_id: int) -> None:
    with SessionLocal() as db:
        d = db.get(Delivery, delivery_id)
        if d is None or d.status != "pending":
            return
        key, error, permanent = _key_of(db, d.signer), None, False
        if is_blocked(db, d.inbox):
            error, permanent = "That server is blocked here.", True
        elif not key:
            error, permanent = "Whoever sent this is gone.", True
        else:
            body = d.payload.encode()
            headers = sign_request("POST", d.inbox, f"{d.signer}#main-key", key, body=body,
                                   extra_headers={"Content-Type": CONTENT_TYPE, "Accept": CONTENT_TYPE})
            db.rollback()                 # nothing held while we wait
            try:
                resp = client().post(d.inbox, content=body, headers=headers, follow_redirects=False)
                heard_from(d.inbox)
                if resp.status_code >= 300:
                    error = f"HTTP {resp.status_code}"
                    permanent = resp.status_code < 500 and resp.status_code not in (401, 408, 429)
            except FetchError as e:
                error, permanent = str(e), True
            except (httpx.HTTPError, httpx.InvalidURL) as e:
                error = str(e) or type(e).__name__
        d.attempts += 1
        d.last_error = error
        if error is None:
            d.status = "done"
        elif permanent or utcnow() - d.created_at > GIVE_UP_AFTER:
            d.status = "failed"
            _undeliverable(db, d)
            log.info("gave up on a delivery to %s: %s", d.inbox, error)
        else:
            wait = min(settings.retry_base * 2 ** (d.attempts - 1), MAX_RETRY_WAIT)
            d.next_attempt_at = utcnow() + timedelta(seconds=wait)
        db.commit()


def _undeliverable(db, d: Delivery) -> None:
    """A proposal or comment that couldn't be delivered: its author should know."""
    activity = json.loads(d.payload)
    if activity.get("type") == "Offer":
        row = db.scalar(select(Proposal).where(Proposal.ap_id == activity["id"], Proposal.status == "sending"))
        if row is not None and row.author.local:
            row.status, row.note = "unanswered", f"The booru's server didn't take it ({d.last_error})."
    elif activity.get("type") == "Create":
        comment = db.scalar(select(Comment).where(Comment.ap_id == activity["id"].removesuffix("#create"), Comment.status == "sending"))
        if comment is not None:
            comment.status = "refused"


_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="fedibooru-deliver")


def _send_in_order(ids: list[int]) -> None:
    for i in ids:
        try:
            _send(i)
        except Exception:
            log.exception("delivery %s failed", i)


def deliver_due(limit: int = 200) -> int:
    """Try every delivery that's due once, those for one inbox in order."""
    with SessionLocal() as db:
        due = db.execute(select(Delivery.id, Delivery.inbox).where(
            Delivery.status == "pending", Delivery.next_attempt_at <= utcnow()).order_by(Delivery.id).limit(limit)).all()
    by_inbox: dict[str, list[int]] = {}
    for i, address in due:
        by_inbox.setdefault(address, []).append(i)
    list(_pool.map(_send_in_order, by_inbox.values()))
    return len(due)


def resend_unanswered() -> None:
    """A proposal that was delivered but never answered may have been lost, or its answer was."""
    with SessionLocal() as db:
        for row in db.scalars(select(Proposal).where(Proposal.status == "sending", Proposal.next_at <= utcnow())).all():
            if utcnow() - row.created_at > GIVE_UP_AFTER:
                row.status, row.note = "unanswered", "The booru's server hasn't answered for a week."
            elif db.scalar(select(Delivery.id).where(Delivery.status == "pending", Delivery.inbox == row.booru.inbox,
                                                     Delivery.payload.contains(row.ap_id)).limit(1)) is None:
                outbound.send_proposal(db, row)
        db.commit()


def fetch_offered(at_once: int = 5) -> None:
    """Fetch pictures that were offered to boorus here, and add them."""
    with SessionLocal() as db:
        ids = db.scalars(select(Proposal.id).where(Proposal.status == "fetching", Proposal.next_at <= utcnow())
                         .order_by(Proposal.next_at).limit(at_once)).all()
        for i in ids:
            row, why = db.get(Proposal, i), ""
            try:
                inbox.take_upload(db, row)
                continue
            except FetchError as e:
                why = str(e)
            except Exception:
                log.exception("couldn't settle upload %s", i)
                why = "Something went wrong here."
            db.rollback()
            row = db.get(Proposal, i)
            row.tries += 1
            row.next_at = utcnow() + timedelta(seconds=settings.retry_base * 4 ** (row.tries - 1))
            if row.tries >= FETCH_TRIES:
                row.status, row.note = "refused", f"The picture couldn't be fetched: {why}"
                outbound.answer(db, row)
            db.commit()


def copy_older_posts() -> None:
    """The whole of a booru that someone here follows, a page at a time."""
    with SessionLocal() as db:
        for booru in db.scalars(select(Booru).where(Booru.local.is_(False), Booru.deleted.is_(False), Booru.backfill_page > 0)
                                .limit(5)).all():
            page = booru.backfill_page
            try:
                more = remote.reachable(booru.domain) and remote.copy_page(db, booru, page)
                if not remote.reachable(booru.domain):
                    continue
                booru.backfill_page = page + 1 if more and page < MAX_PAGES else 0
            except FetchError as e:
                db.rollback()
                log.info("couldn't copy older posts of %s: %s", booru.address, e)
                if e.gone:
                    booru.backfill_page = 0
            db.commit()


def tidy() -> None:
    with SessionLocal() as db:
        now = utcnow()
        db.execute(delete(Delivery).where(Delivery.status != "pending", Delivery.created_at < now - timedelta(days=14)))
        away = select(User.id).where(User.local.is_(False))
        db.execute(delete(Proposal).where(Proposal.author_id.in_(away), Proposal.updated_at < now - timedelta(days=60),
                                          Proposal.status == "refused"))
        for row in db.scalars(select(Proposal).where(Proposal.status == "unanswered", Proposal.file.is_not(None))).all():
            sha256, _, ext = row.file.partition(".")
            row.file = None
            db.info.setdefault("files", []).append((sha256, ext))
        db.commit()
        posts.clean_files(db)
        from ..addresses import forget_old
        forget_old(db)


class Worker:
    def __init__(self) -> None:
        self._stop, self._wake = threading.Event(), threading.Event()
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        self._stop.clear()
        self._threads = [threading.Thread(target=self._deliver, name="fedibooru-delivery", daemon=True),
                         threading.Thread(target=self._jobs, name="fedibooru-jobs", daemon=True)]
        for t in self._threads:
            t.start()

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        for t in self._threads:
            t.join(timeout=5)

    def _deliver(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            try:
                if deliver_due():
                    continue
            except Exception:
                log.exception("delivery stopped for a moment")
            self._wake.wait(1.0)

    def _jobs(self) -> None:
        tidied = 0.0
        while not self._stop.wait(1.0):
            jobs = [resend_unanswered, fetch_offered, copy_older_posts]
            if time.monotonic() - tidied > 6 * 3600 or not tidied:
                jobs.append(tidy)
                tidied = time.monotonic()
            for job in jobs:
                try:
                    job()
                except Exception:
                    log.exception("%s failed", job.__name__)


worker = Worker()
