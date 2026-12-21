"""Addresses. The ones marked (id) are ActivityPub ids and can never change."""

from __future__ import annotations

import secrets
from urllib.parse import urlsplit

from .config import settings


def base() -> str:
    return settings.base_url


def is_local(url: str | None) -> bool:
    return bool(url) and (url == base() or url.startswith(base() + "/"))


def host_of(url: str | None) -> str:
    """Host and port, lower case."""
    return urlsplit(url or "").netloc.lower()


def user(name: str) -> str:            # (id)
    return f"{base()}/u/{name}"


def booru(name: str) -> str:           # (id)
    return f"{base()}/b/{name}"


def post(booru_name: str, number: int) -> str:   # (id)
    return f"{base()}/b/{booru_name}/{number}"


def new_comment() -> str:              # (id)
    return f"{base()}/comment/{secrets.token_urlsafe(12)}"


def new_proposal() -> str:             # (id)
    return f"{base()}/proposal/{secrets.token_urlsafe(16)}"


def new_message() -> str:              # (id)
    return f"{base()}/message/{secrets.token_urlsafe(12)}"


def new_activity(kind: str) -> str:    # (id)
    return f"{base()}/activities/{kind}/{secrets.token_urlsafe(12)}"


def instance_actor() -> str:           # (id)
    return f"{base()}/actor"


def shared_inbox() -> str:
    return f"{base()}/inbox"
