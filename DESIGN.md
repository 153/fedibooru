# Fedibooru design

Status: 2026-12-22. Stage 1 (section 8) is built, with the differences listed in section 10. Stages 2 and 3 are built
except for what section 8 marks **not built yet**. Beyond the stages, these are built too: related tags, random posts,
Atom feeds, statistics, up and down votes on posts and comments, flags (asking in the open, with a reason, for a post to be removed), the
moderation tools in section 6, people's own pages, direct messages (section 3) and artist pages (section 4). The flagship server,
[fedibooru.net](https://fedibooru.net), is running. (Decided) How Lemmy and Fedibbs show a post hasn't been tried.

Fedibooru is an image board server of the "booru" kind, where pictures are found by their tags. It federates over
ActivityPub, as [Fedibbs](https://fedibbs.net) does for forums and [Fediwiki](https://fediwiki.net) for wikis. A server
hosts many **boorus**, and any member can start one, as on booru.org. People on other servers can follow a booru, and add
to it with the account they already have.

> Start a booru in a minute. Anyone on the network can browse it, tag it and add to it.

**Decided** means the project's owner asked for it. Everything else is **proposed**: a working default, open to change.

## 1. Principles

1. **It works like a booru.** Tag search, a grid of thumbnails, a tag list at the side. Shimmie2 is the model. (Decided)
2. **Anyone can start their own booru,** as on booru.org. (Decided)
3. **It's part of the Fediverse.** (Decided) Federation is in the first version, not added later.
4. **A booru's home server has the last word** on what's in it. Other servers propose.
5. **Pleasant alone.** A server with one booru and no others around should still be worth running.

## 2. Terms

| Term | Meaning |
|---|---|
| **Server** | One Fedibooru installation, at one domain |
| **Booru** | One collection on a server, with its own posts, tags, moderators and rules |
| **Post** | One picture, with its tags, rating, source and comments |
| **Home server** | The server a booru lives on |
| **Copy** | What another server keeps of a post: its details and a thumbnail |

## 3. Boorus

- The address is `!cats@server`, and on the web `/b/cats`. A booru from elsewhere is at `/b/cats@b.org`.
- It exists at once, and whoever started it moderates it. There's a daily limit, and admins can keep creation to themselves.
- Users and boorus share one pool of names. Names can't be changed, and a deleted one is never reused.
- Each has a name, description, logo, accent colour, rules, and a rating limit (section 6).
- Who can upload: **anyone with an account**, **review newcomers** (the default), or **approved people only**.
- With review, trust is earned and lost in each booru by itself. Someone's posts stop waiting after 3 approved ones, and
  wait again if moderators removed 3 of their last 10. Copies and posts people remove themselves don't count. While
  they wait, a person can have 5 posts in the queue, one more for each approved post and one less for each removed one.
  Admins can change these numbers, and moderators can approve someone for good.
- Each booru has its own tags. `jaguar` can be a cat in one and a car in another.
- The server's front page lists its boorus and can search all of them.
- A moderator can download a whole booru, files included, and restore it elsewhere. **Not built yet.**

As on booru.org, a booru can also have a subdomain: `cats.server/12` shows `/b/cats/12`. This is optional, because it needs
a wildcard certificate. When it's on, that's where people are: browsers that open the long address are sent to
the subdomain, and links lead there. `!name@server` and all ids stay the same, and software that asks a subdomain is sent
to the long address. Pages outside a booru stay at the main address. One layer in front of the app does it all: see `subdomains.py`.

**People**

- The address is `@ann@server`, and on the web `/u/ann`. Someone from elsewhere is at `/u/ann@b.org`.
- Each person has a page of their own: a name, a few lines about them, a picture, a banner, up to four links or labelled
  lines (such as pronouns), a colour, CSS of their own under the same rules as a booru's, up to twelve uploads shown
  first, and their uploads and, if they choose, favourites. Someone who sees everything in their own look sees it without
  the page's colour and CSS. Pictures, banner and links go out on their actor; those of people elsewhere are shown here.
- **Direct messages** go between two people, here or anywhere on the fediverse: to Mastodon they're private mentions.
  People choose who may write to them (anyone, people on this server, or nobody; someone they wrote to first may always
  answer), can block someone without them being told, take back what they sent, and report what they get. Messages
  aren't encrypted, and the messages page says so; admins see one only when its recipient reports it. There are hourly
  limits, lower for new accounts, and the blocked words and links apply.

## 4. Posts and tags

**Artists**

- Each artist has one page for the whole server, at `/artist/name`: their other names, a few lines about them, links,
  their fediverse account, and their work in every booru here. Tags belong to one booru, so the page gathers any artist
  tag, in any booru here, named as the artist or one of their other names. Searching for any of their names finds all
  of it. Where a booru's tag of that name is someone else, admins unlink that booru.
- Anyone past the new-account hours can edit a page, and every version is kept. Admins can lock one.
- Someone here can claim a page as theirs, and admins decide. Once it's theirs, they can edit and lock it, their name
  shows on posts tagged with them, and their own page links to it.
- **Do not post.** At an artist's request, admins can mark them so; uploads and tag changes that add their tag are
  then refused in every booru here, proposals from other servers included. The artist can lift it.
- Artist pages stay on their server for now: they aren't sent to other servers.

**Posts**

- JPEG, PNG, GIF and WebP pictures, MP3 sound, and MP4 and WebM video. With ffmpeg installed, a video's thumbnail is a
  frame from it and files that can't be played are refused; without it, videos get a plain tile. Sound always gets a
  music-note tile.
- Location and camera details are removed on upload: from pictures, and from the parts of MP4 and WebM files where phones
  put them.
- The same file can't be added twice to one booru. Near-duplicates are pointed out, not refused. **Not built yet:**
  only exact copies are caught.
- Each has tags, a rating, a source address, an optional description, a score, favourites and comments.
- Files are kept on disk under their SHA-256, so two boorus on one server can share a file. Details are in the database.

**Tags**

- Lowercase, with `_` for spaces, separated by spaces when typed.
- Each has a type with its own colour: general, artist, character, series or meta. Typing `artist:name` sets it.
- **Aliases** (`kitty` becomes `cat`) and **implications** (`kitten` adds `cat`) are set by a booru's moderators, on
  its Aliases page. Members can suggest them, with a reason; others vote and discuss, and a moderator decides. Votes
  only advise, as one bad alias can change thousands of posts. Suggestions stay on this server. Making one changes the posts that have the tag now, with an entry in each post's history. A search
  for an alias finds its tag, and suggestions show it as `kitty → cat`. Taking one away leaves posts as they are.
  Implications can chain but not go round in a circle. They apply in boorus here: posts copied from elsewhere keep the
  tags their home gave them.
- Anyone who may upload may change tags. Every change is kept in a history and can be undone.
- The tag box suggests tags as you type, with how often each is used.

**Search**

| Typed | Finds |
|---|---|
| `cat hat` | both tags |
| `cat -hat` | `cat` without `hat` |
| `~cat ~dog` | either |
| `cat*` | tags starting with `cat` |
| `rating:safe` `user:bob` `source:pixiv` | by detail |
| `score:>10` `width:>=1920` `id:<500` | by number |
| `order:score` `order:random` | sorted |

Each person can keep a list of hidden tags, which works on every booru.

## 5. Federation

| Booru concept | ActivityPub |
|---|---|
| Booru | `Group` actor, following [FEP-1b12](https://codeberg.org/fediverse/fep/src/branch/main/fep/1b12/fep-1b12.md) |
| Person | `Person` actor |
| Post | `Note` by the uploader, with the picture as its attachment. The booru sends it on with `Announce` |
| Tags | `Hashtag`s for other software, and the exact tags and types in a property of our own |
| Upload to a booru elsewhere | `Offer` of the post, answered with `Accept`, `TentativeAccept` (held) or `Reject` |
| Tag change | `Offer` of a change, answered the same way |
| Comment | `Note` in reply |
| Direct message | `Note` to one person, not public, with a `Mention` of them: a private mention to Mastodon |
| Favourite | `Like` |

- **Tag changes are sent as tags to add and tags to remove,** not as a full list. Two people tagging one post
  at once then don't conflict, and the same change sent twice does nothing.
- `Offer` and its answers are what Fediwiki already does for edits and pictures. That code and its tests are the start.
- Servers copy details and thumbnails. The full picture stays on the home server and is fetched when someone opens it,
  so following a large booru doesn't fill a small server's disk.
- `Note` is proposed because Mastodon and Pixelfed should then show the picture itself, not a link. How Lemmy and
  Fedibbs treat it has to be tried before the format is fixed.

**What each can do**

| Action | Fedibooru | Mastodon, Pixelfed, Lemmy and the rest |
|---|---|---|
| Follow, favourite, boost, report | Yes | Yes |
| Comment | Yes | Yes, unless the booru turns it off. Newcomers' comments are held |
| Upload, change tags | Where the booru allows it | No |

## 6. Ratings, moderation and the law

Hosting strangers' pictures is the riskiest part of this project, so these are in the first version.

- Every post is **safe**, **questionable** or **explicit**. Uploaders have to choose.
- The server's admin sets the highest rating allowed, and each booru can be stricter. **The default is safe only.**
- Visitors see safe posts. Others are shown only to people who say they're adults and turn them on. They're sent to
  other software marked `sensitive`.
- Sexual content involving minors, drawn or not, is forbidden on every booru, and no setting allows it. Tags that stand
  for it can't be used, and posts with them aren't copied or imported. That list is the setting `forbidden_tags`, which
  admins can change on the admin page, even taking off the usual ones; the page warns when they have, and the change
  is in the public moderation log. The rule itself doesn't change.
- Anyone can report a post, without an account. Reports go to the booru's moderators **and** the server's admins.
- Removing a post deletes its file and thumbnails, asks other servers to do the same, and can ban the file's hash so
  that it can't come back.
- Admins can block other servers, or take their posts without thumbnails (**not built yet**).
- Each person and booru has a storage limit.
- Moderators can ban people, lock a post's tags, and approve held uploads. An uploader's first few are held.
- There's a contact address for takedowns on every page.
- For a flood of spam: the admin can make the server read-only, hold everything from young accounts, pause
  federation and close sign-ups; each booru can pause uploads or comments or hold everything. New accounts get lower
  limits and can't add links for their first day.
- Afterwards, one step cleans up after someone: their posts, comments and pools go, their tag changes and wiki edits
  are undone, their votes and flags are taken back, and they're suspended (an admin, for every booru here) or banned
  (a moderator, for one booru). A preview shows what will go first. Admins see the newest accounts in a list and can
  act on many at once; moderators can approve or turn down many waiting posts at once.
- Before it happens: lists of blocked and held words and links, for the server and for each booru; sign-up by invite
  while sign-ups are closed, with each account remembering whose invite it used; limiting a server, so that what its
  people send waits for a moderator, rather than blocking it; suspensions and booru bans that end by themselves; and a
  list of banned pictures, to which a picture can be added before anyone posts it.
- The network address of signing up and of the last login is kept for 30 days by default (the admin can change it, or
  turn it off), so that accounts from one network stand out and a network can be stopped from signing up. Only admins
  see addresses; the public log never names them; the about and sign-up pages say they're kept and for how long; and
  deleting an account forgets them.
- Each booru can set rules for uploads (smallest size, fewest tags, a source), hide a post once enough people flag it
  until a moderator decides (flags from new accounts don't count), and block servers from taking part in it.
  Moderators can keep private notes about people, each booru its own and the admins theirs.
- A direct message reported by its recipient goes to the admins' list of reported messages, and, if the recipient asks,
  to the sender's server without their name. Admins can't read any other message.

An admin of a public server should look up the duties in their own country, such as registering for takedown
notices, age checks, and reporting illegal material. Matching against databases of known illegal pictures, such as
PhotoDNA, is left out for now: it needs an agreement with whoever runs them, and can be added later.

## 7. Code

- Public domain under the [Unlicense](LICENSE), like its siblings. **Shimmie2 is under the GPL, so we can copy its ideas
  but none of its code.**
- The same stack: Python, FastAPI, SQLAlchemy, SQLite, Jinja templates and Pillow.
- Start from copies of Fediwiki's accounts, signatures, delivery queue, safe fetching, settings, themes, spam tools and
  translations. Leave out wiki text, merging and forks.
- Tag search runs on an indexed table of posts and tags. Aim for a search in under 0.2 seconds with 100,000 posts, and
  test that from the start.

## 8. Stages

**Stage 1: boorus that federate**

1. Accounts, starting a booru, and its settings
2. Upload, thumbnails, tags with types, tag history, search, suggestions
3. Ratings, hidden tags, reports, review of newcomers, bans, banned files, storage limits
4. Comments, favourites and score
5. Following boorus on other servers; uploading, tagging and commenting there
6. Following from Mastodon, with pictures shown

Done when two real servers pass an automated test in which someone on one follows a booru on the other, uploads a
picture that is held and approved, changes its tags, comments, and sees it removed everywhere by a moderator.

Built.

**Stage 2: what booru regulars expect**

1. Aliases and implications. Built.
2. Pools (ordered sets, such as comics), and parent and child posts. Built.
3. Notes: translations placed on a part of the picture. **Not built yet.**
4. Video. Built, and sound.
5. Near-duplicate detection. **Not built yet.**
6. Uploading many at once, and changing the tags of many at once. Built.

**Stage 3: opening up**

1. Download and restore a booru, with an admin's approval. **Not built yet.**
2. Import from Shimmie2 and other boorus. Built for Shimmie2.
3. A Danbooru-style API, so that existing booru apps and uploaders work. Built, under each booru's address.
4. Wiki pages for tags. Built.
5. Custom styles and, perhaps, subdomains. Styles are built, for boorus and for people's pages; subdomains aren't.

**Later**

1. Matching uploads against databases of known illegal pictures, such as PhotoDNA (section 6). Set aside. (Decided)
2. Taking a server's posts without their thumbnails (section 10).

## 9. Open questions

1. Will the flagship server allow more than safe pictures? It decides the host, the law that applies and the workload.
2. Should people on Mastodon be able to upload by mentioning a booru? Easy to abuse, so not for now.
3. How large may a file be? Proposed: 10 MB a picture.

## 10. What stage 1 does differently

- Votes travel as Fedibooru's own `BooruVote`, and Lemmy's `Dislike` counts as a down vote; a `Like` stays a favourite.
  A booru can count only votes from its own server. See [PROTOCOL.md](PROTOCOL.md), section 6.
- The browser loads a full picture straight from the post's home server, which therefore sees the visitor's address.
- A post from someone on another server is credited to `@boorubot`, because Mastodon refuses it otherwise. See
  [PROTOCOL.md](PROTOCOL.md), section 4.
- A booru can also limit comments to people on Fedibooru servers.
- Not built yet: taking a server's posts without their thumbnails. **It belongs before a public launch.**
