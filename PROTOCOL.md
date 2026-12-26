# The Fedibooru protocol, version 1

How boorus talk to each other and to the rest of the Fediverse. It's ActivityPub, with groups after
[FEP-1b12](https://codeberg.org/fediverse/fep/src/branch/main/fep/1b12/fep-1b12.md) and a few properties of our own. Anyone may implement it.

Our own names are under `urn:fedibooru:ns:`, so they depend on nobody's domain. Documents have the full `@context`, but
servers read them as plain JSON: use the short names below.

## 1. The basics

- A booru's **home server** has the last word. Others propose, and keep what it tells them.
- Every POST is signed with HTTP Signatures (`rsa-sha256`, over `(request-target)`, `host`, `date` and `digest`) by the
  activity's `actor`. Nothing inside a message is believed because of a name written in it.
- An activity's `id` is on its actor's host. A server may be sent the same one twice, and does it once.
- GET the address of a person, booru, post or comment with `Accept: application/activity+json` for its object. WebFinger
  finds people and boorus, which share one pool of names: `acct:cats@example.com`.
- A removed post answers 410.

## 2. A booru

A `Group` with these besides the usual properties:

| Property | Meaning |
|---|---|
| `booruProtocol` | `1`. What tells a booru from other groups |
| `posts` | An `OrderedCollection` of its posts in full, newest first |
| `maxRating` | `safe`, `questionable` or `explicit` |
| `uploadPolicy` | `anyone`, `review` (newcomers are held) or `approved` |
| `commentPolicy` | `anyone`, `members` (only from boorus' own software) or `nobody` |
| `maxFileBytes` | The largest picture it takes |
| `remoteVotes` | `false` if it counts only votes from its own server. Missing means `true` |
| `description`, `rules`, `accent` | Plain text, and the name of a colour |

## 3. A post

```json
{
  "id": "https://example.com/b/cats/12",
  "type": "Note",
  "attributedTo": "https://example.com/u/ann",
  "audience": "https://example.com/b/cats",
  "content": "<p>In the snow</p>",
  "sensitive": false,
  "attachment": [{"type": "Image", "mediaType": "image/png", "url": "https://example.com/…", "width": 1200, "height": 800}],
  "tag": [{"type": "Hashtag", "name": "#cat", "href": "…"}],
  "number": 12,
  "rating": "safe",
  "booruTags": [{"name": "cat", "tagType": "general"}, {"name": "mei", "tagType": "artist"}],
  "sourceUrl": "https://example.org/original",
  "description": "In the snow",
  "sha256": "…",
  "fileSize": 48211,
  "thumbnail": "https://example.com/thumb/12",
  "uploader": "https://example.com/u/ann",
  "favourites": 3,
  "score": 4,
  "upVotes": 5,
  "downVotes": 1,
  "commentVotes": [{"id": "https://example.org/comment/5", "upVotes": 2, "downVotes": 0}],
  "tagsLocked": false
}
```

The attachment's `type` is `Video` for `video/mp4` and `video/webm`, and `Audio` for `audio/mpeg`, which has no width or
height. A post's `mediaType` is one of those or `image/jpeg`, `image/png`, `image/gif` or `image/webp`.

Tags are lowercase with `_` for spaces. `tagType` is `general`, `artist`, `character`, `series` or `meta`. `score` is
`upVotes` less `downVotes`; a post without them is from an older server, whose score was its `favourites`. `content`,
`tag` and `attachment` are for other software; boorus read the rest. Copies keep the details and the thumbnail. The
full picture stays on the home server, and `sha256` is the hash of it.

## 4. Who a post is credited to

`uploader` is whoever uploaded it. `attributedTo` is the same person if they're on the booru's server. If they aren't,
it's a `Service` there called `boorubot`, because Mastodon refuses a post whose author is on another host than its id.
The `content` then names the uploader.

## 5. Proposing

A person sends an `Offer` to a booru's inbox, with the booru as `target`. Sent again with the same `id`, it's only
answered again.

**An upload:**

```json
{"type": "Offer", "actor": "https://b.org/u/bob", "target": "https://example.com/b/cats",
 "object": {"type": "BooruUpload", "url": "https://b.org/…", "sha256": "…", "rating": "safe",
            "booruTags": [{"name": "cat"}], "sourceUrl": "", "description": ""}}
```

`url` has to be on the actor's own host and work until the answer comes. The home server fetches the picture and checks
it against `sha256`.

**A change to a post:**

```json
{"type": "BooruTagChange", "post": "https://example.com/b/cats/12",
 "addTags": [{"name": "snow"}, {"name": "mei", "tagType": "artist"}], "removeTags": [{"name": "rain"}]}
```

It lists what to add and remove, never all tags, so that two changes at once don't undo each other. `rating`, `sourceUrl`
and `description` may be given too, if they change.

**The answer** comes from the booru, with the `Offer`'s id as `object`:

| Type | Meaning |
|---|---|
| `Accept` | Done. `result` is the post as it is now |
| `TentativeAccept` | Held for a moderator. `Accept` or `Reject` follows |
| `Reject` | Not accepted. `summary` says why |

A sender that hears nothing sends the `Offer` again, waiting longer each time.

## 6. Comments, favourites and reports

- **Comment:** `Create` of a public `Note` whose `inReplyTo` is the post or a comment on it. Boorus add
  `"booruComment": true`, and then get an `Accept`, `TentativeAccept` or `Reject` of the `Create`. Others get no answer.
- **Favourite:** `Like` of the post, and `Undo` of it.
- **Vote:** `BooruVote` of the post, sent to the booru. It carries the whole vote, so there is nothing to undo: `vote` is
  `1` (up), `-1` (down) or `0` (taken back), and `published` says when it was made; one older than the vote the booru
  holds is ignored. The booru's copies learn the new score when they next fetch the post.

  ```json
  {"id": "https://example.org/activities/9", "type": "BooruVote", "actor": "https://example.org/u/bob",
   "to": ["https://example.com/b/cats"], "object": "https://example.com/b/cats/12", "vote": -1,
   "published": "2026-12-22T10:00:00.000Z"}
  ```

  `Dislike` of the post, as Lemmy sends it, is a down vote, and `Undo` of it takes the vote back. A `Like` stays a
  favourite, as Mastodon means it, wherever it comes from. A booru whose `remoteVotes` is `false` counts only votes from
  its own server, and ignores the rest.
- **Vote on a comment:** the same, with the comment as `object`. Comments have no favourites, so a `Like` of one is an
  up vote, and `Undo` of it takes the vote back. A post's `commentVotes` lists its comments that have votes, each with
  `id`, `upVotes` and `downVotes`, and that's how the booru's copies learn their scores.
- **Report:** `Flag` of the post. Fedibooru sends it from the server's own actor, without saying who reported.
- **Taking something back:** `Delete` of one's own comment or post, sent to the booru.

## 7. People and direct messages

A person's actor has `icon` (their picture), `image` (their banner) and `attachment`: up to four `PropertyValue`s with
`name` and an HTML `value`, links carrying `rel="me"`. Fedibooru reads the same from other servers' people, and shows
their pictures from where they are.

A **direct message** is `Create` of a `Note` addressed only to its recipient: `to` is their id, `cc` is empty, and it
has a `Mention` of them. `content` starts with that mention; `source.content` has the plain text. `inReplyTo` is the
last message between the two, and `"directMessage": true` is set for software that looks for it. It's delivered to the
recipient's own inbox, never a shared one. Mastodon shows it as a private mention and sends answers the same way.

A `Note` that comes in is taken as a message when it isn't addressed to the public, names someone here, and doesn't
answer a post or comment here. Its id must be on its sender's server. A mention of the recipient at the start of the
text is left out. `Delete` of it takes it back. A report of a message goes to its sender's server as a `Flag` of the
sender and the message, from the server's own actor, if the person reporting it asks for that.

## 8. What followers get

`Follow` a booru to get, as an `Announce` from it:

| Inside the `Announce` | When |
|---|---|
| `Create` of a post | It's new. The same post is also announced by its address alone, which Mastodon shows as a boost |
| `Update` of a post | Its tags or details changed. The post is complete, and replaces the copy |
| `Create` of a comment | A comment was accepted |
| `Delete` of a post or comment | It was removed. Delete the copy, thumbnail too |

A booru may only speak for its own posts. Followers check that a post's `id` is under the booru's, and fetch a comment
from its author's server if that isn't the booru's. A removed post is also sent as a plain `Delete` from its
`attributedTo`.

A server that only allows some ratings doesn't keep posts above them, and drops a copy whose rating rises above them.
