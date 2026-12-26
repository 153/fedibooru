"""ActivityPub: how boorus here talk to other servers. The messages are described in PROTOCOL.md."""

from __future__ import annotations

from datetime import datetime, timezone

PUBLIC = "https://www.w3.org/ns/activitystreams#Public"

CONTEXT = [
    "https://www.w3.org/ns/activitystreams",
    "https://w3id.org/security/v1",
    {
        "fb": "urn:fedibooru:ns:",
        "Hashtag": "as:Hashtag",
        "schema": "http://schema.org#",
        "PropertyValue": "schema:PropertyValue",
        "value": "schema:value",
        "manuallyApprovesFollowers": "as:manuallyApprovesFollowers",
        "discoverable": "http://joinmastodon.org/ns#discoverable",
        "sensitive": "as:sensitive",
        "postingRestrictedToMods": "https://join-lemmy.org/ns#postingRestrictedToMods",
        "commentsEnabled": "https://joinpeertube.org/ns#commentsEnabled",
        "BooruUpload": "fb:BooruUpload",
        "BooruTagChange": "fb:BooruTagChange",
        "booruProtocol": "fb:booruProtocol",
        "maxRating": "fb:maxRating",
        "uploadPolicy": "fb:uploadPolicy",
        "commentPolicy": "fb:commentPolicy",
        "maxFileBytes": "fb:maxFileBytes",
        "rules": "fb:rules",
        "accent": "fb:accent",
        "posts": {"@id": "fb:posts", "@type": "@id"},
        "post": {"@id": "fb:post", "@type": "@id"},
        "number": "fb:number",
        "rating": "fb:rating",
        "booruTags": {"@id": "fb:booruTags", "@container": "@list"},
        "tagType": "fb:tagType",
        "addTags": {"@id": "fb:addTags", "@container": "@list"},
        "removeTags": {"@id": "fb:removeTags", "@container": "@list"},
        "sourceUrl": "fb:sourceUrl",
        "description": "fb:description",
        "sha256": "fb:sha256",
        "fileSize": "fb:fileSize",
        "thumbnail": {"@id": "fb:thumbnail", "@type": "@id"},
        "uploader": {"@id": "fb:uploader", "@type": "@id"},
        "favourites": "fb:favourites",
        "score": "fb:score",
        "upVotes": "fb:upVotes",
        "downVotes": "fb:downVotes",
        "remoteVotes": "fb:remoteVotes",
        "BooruVote": "fb:BooruVote",
        "vote": "fb:vote",
        "commentVotes": "fb:commentVotes",
        "tagsLocked": "fb:tagsLocked",
        "booruComment": "fb:booruComment",
    },
]

CONTENT_TYPE = "application/activity+json"
ACCEPT = f'{CONTENT_TYPE}, application/ld+json; profile="https://www.w3.org/ns/activitystreams"'


def wants_activitypub(accept: str | None) -> bool:
    accept = (accept or "").lower()
    return "application/activity+json" in accept or "application/ld+json" in accept


def as_list(value) -> list:
    return [] if value is None else value if isinstance(value, list) else [value]


def id_of(value) -> str | None:
    """The id of an object given in full or by its address."""
    if isinstance(value, dict):
        value = value.get("id")
    return value if isinstance(value, str) else None


def text_of(value, default: str = "") -> str:
    return value if isinstance(value, str) else default


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds") + "Z"


def parse_time(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt
    except (ValueError, OverflowError):
        return None
