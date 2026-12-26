"""One server, through its pages."""

import hashlib
import html
import io
import itertools
import re

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select

from conftest import csrf_of, picture
from fedibooru import files, posts, search, tags
from fedibooru import subdomains
from fedibooru.app import app, create_app
from fedibooru.config import settings
from fedibooru.db import SessionLocal
from fedibooru.errors import ServiceError
from fedibooru.models import Booru, Comment, Post, Report, Tag, TagAlias, TagChange, User

_n = itertools.count(1)


class Person:
    def __init__(self, name=None):
        self.name = name or f"person{next(_n)}"
        self.c = TestClient(app, follow_redirects=False)
        self.c.__enter__()
        if name != "guest":
            assert self.post("/register", page="/register", username=self.name, password="correct horse", agree="true").status_code == 303

    def get(self, path, status=200):
        r = self.c.get(path, follow_redirects=True)
        assert r.status_code == status, (path, r.status_code, r.text[-1500:])
        return r.text

    def post(self, path, page="/help", files=None, **data):
        data["csrf"] = csrf_of(self.c.get(page, follow_redirects=True).text)
        return self.c.post(path, data=data, files=files)

    def booru(self, name=None, policy="anyone", rating="explicit"):
        name = name or f"booru{next(_n)}"
        assert self.post("/new-booru", name=name, title=name.title(), upload_policy=policy, max_rating=rating).status_code == 303
        return name

    def upload(self, booru, tags="", rating="safe", data=None, status=303, **more):
        r = self.post(f"/b/{booru}/upload", tags=tags, rating=rating, files={"picture": ("x.png", data or picture(), "image/png")}, **more)
        assert r.status_code == status, r.text[-1500:]
        return r.headers.get("location") if status == 303 else r.text

    def edit(self, path, now, before, **more):
        return self.post(f"{path}/edit", tags=now, before=before, **more)

    def wants(self, rating):
        assert self.post("/settings/view", rating=rating, adult="true").status_code == 303


@pytest.fixture(scope="module")
def admin():
    return Person("root_person")


@pytest.fixture
def ann(admin):
    return Person()


@pytest.fixture
def bob(admin):
    return Person()


@pytest.fixture
def guest(admin):
    return Person("guest")


def load(path):
    booru, number = re.match(r"/b/(\w+)/(\d+)", path).groups()
    with SessionLocal() as db:
        b = db.scalar(select(Booru).where(Booru.name == booru))
        post = posts.get(db, b, int(number))
        assert post.booru and post.uploader               # load them while there's a session
        return post, tags.names_of(db, post)


def found(booru, text, user=None):
    with SessionLocal() as db:
        b = db.scalar(select(Booru).where(Booru.name == booru)) if booru else None
        who = db.scalar(select(User).where(User.username == user)) if user else None
        return [p.number for p in search.find(db, text, b, who)[0]]


def count(booru, name):
    with SessionLocal() as db:
        return db.scalar(select(Tag.count).join(Booru, Tag.booru_id == Booru.id).where(Booru.name == booru, Tag.name == name))


def test_every_page_opens(admin, ann, guest):
    b = ann.booru()
    path = ann.upload(b, "cat artist:mei", description="see >>1 and https://example.com/x.", source="https://example.com/a")
    ann.post(f"{path}/comment", text="hello <b>there</b>")
    for who in (admin, ann, guest):
        for page in ("/", "/posts", "/posts?q=cat", "/boorus", "/about", "/help", "/log", f"/b/{b}", f"/b/{b}/posts", f"/b/{b}?q=cat", f"/b/{b}/comments", f"/b/{b}/about",
                     f"/b/{b}/tags", f"/b/{b}/aliases", path, f"{path}?q=cat", f"{path}/history", f"{path}/report", f"/u/{ann.name}", "/static/site.js"):
            who.get(page)
    for page in ("/settings", "/sent", "/reports", "/new-booru", f"/b/{b}/upload", f"/b/{b}/settings", f"/b/{b}/review"):
        ann.get(page)
        assert guest.c.get(page).status_code == 303
    admin.get("/admin")
    ann.get("/admin", 403)
    guest.get("/nothing", 404)
    guest.get("/b/nothing", 404)
    guest.get(f"/b/{b}/999", 404)
    html = guest.get(path)
    assert "hello &lt;b&gt;there&lt;/b&gt;" in html and f'href="/b/{b}/1"' in html and 'href="https://example.com/x"' in html


def test_upload_and_files(ann, guest):
    b, data = ann.booru(), picture()
    path = ann.upload(b, "Red_Hat  cat,cat", data=data)
    post, names = load(path)
    assert names == ["cat", "red_hat"] and (post.width, post.height) == (64, 48) and post.status == "live"
    r = guest.c.get(post.file_src)
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and "immutable" in r.headers["cache-control"]
    assert guest.c.get(post.thumb_src).headers["content-type"] == "image/webp"
    assert "already here" in ann.upload(b, data=data, status=409)
    assert "this server can read" in ann.upload(b, data=b"<svg onload=alert(1)>", status=400)
    other = ann.booru()
    second = ann.upload(other, data=data)                         # one file, two posts
    ann.post(f"{path}/remove")
    assert guest.c.get(post.file_src).status_code == 200
    ann.post(f"{second}/remove")
    assert guest.c.get(post.file_src).status_code == 404 and not files.path(post.sha256, "png").exists()
    guest.get(path, 410)
    ann.upload(b, rating="", status=400)
    assert load(ann.upload(b))[1] == ["tagme"]


@pytest.mark.parametrize("kind", ["JPEG", "PNG", "WEBP"])
def test_private_details_are_removed(kind):
    exif = Image.Exif()
    exif[0x010F] = "SecretCamera"
    exif.get_ifd(0x8825)[1] = "N"
    data = picture(kind, exif=exif)
    assert b"SecretCamera" in data
    clean = files.read(data)
    assert b"SecretCamera" not in clean.data
    a, b = (Image.open(io.BytesIO(d)).convert("RGB").tobytes() for d in (data, clean.data))
    assert a == b                                                 # and the picture is as it was
    assert files.read(clean.data).sha256 == clean.sha256          # doing it again changes nothing


def test_several_at_once(ann):
    b, same = ann.booru(), picture()
    three = [("picture", (f"{n}.png", data, "image/png")) for n, data in (("a", picture()), ("b", same), ("c", same))]
    r = ann.post(f"/b/{b}/upload", tags="cat", rating="safe", each=["one", "", "three"], files=three)
    assert r.status_code == 200 and "a.png</a> is added" in r.text and "c.png: This picture is already here" in r.text
    assert load(f"/b/{b}/1")[1] == ["cat", "one"] and load(f"/b/{b}/2")[1] == ["cat"] and found(b, "three") == []
    json = {"Accept": "application/json"}
    ok = ann.c.post(f"/b/{b}/upload", data={"csrf": csrf_of(ann.get(f"/b/{b}/upload")), "tags": "dog", "rating": "safe", "each": "x"},
                    files={"picture": ("d.png", picture(), "image/png")}, headers=json)
    assert ok.status_code == 200 and ok.json() == {"go": f"/b/{b}/3", "number": 3, "note": ""}
    assert load(f"/b/{b}/3")[1] == ["dog", "x"]
    bad = ann.c.post(f"/b/{b}/upload", data={"csrf": csrf_of(ann.get(f"/b/{b}/upload")), "rating": "safe"},
                     files={"picture": ("e.png", same, "image/png")}, headers=json)
    assert bad.status_code == 409 and "already here" in bad.json()["problem"]
    alone = ann.c.post(f"/b/{b}/upload", data={"csrf": csrf_of(ann.get(f"/b/{b}/upload")), "rating": "safe", "alone": "1"},
                       files={"picture": ("f.png", picture(), "image/png")}, headers=json)
    assert alone.json() == {"go": f"/b/{b}/4"}


def test_mpo_keeps_the_first_picture():
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), "red").save(buf, "MPO", save_all=True, append_images=[Image.new("RGB", (40, 30), "blue")])
    got = files.read(buf.getvalue())
    assert (got.ext, got.media_type, got.width, got.height) == ("jpg", "image/jpeg", 40, 30)
    again = Image.open(io.BytesIO(got.data))
    assert again.format == "JPEG" and again.getpixel((20, 15))[0] > 200 and len(got.data) < len(buf.getvalue())


def test_turned_jpeg_and_animation():
    exif = Image.Exif()
    exif[0x0112] = 6
    clean = files.read(picture("JPEG", size=(60, 40), exif=exif))
    assert (clean.width, clean.height) == (40, 60)
    buf = io.BytesIO()
    frames = [Image.new("RGB", (20, 20), c) for c in ("red", "blue")]
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:])
    assert Image.open(io.BytesIO(files.read(buf.getvalue()).data)).n_frames == 2
    for bad in (b"", b"GIF89a", b"not a picture", picture()[:60]):
        with pytest.raises(ServiceError):
            files.read(bad)


def test_search(ann, bob):
    b = ann.booru()
    for text, rating in (("cat hat", "safe"), ("cat red_hat", "safe"), ("dog", "questionable"), ("artist:mei cat", "explicit")):
        ann.upload(b, text, rating, source="https://example.com/1" if text == "dog" else "")
    ann.wants("explicit")
    bob.post(f"/b/{b}/1/favourite", action="add")
    bob.post(f"/b/{b}/1/vote", value="1")
    me = ann.name
    assert found(b, "", me) == [4, 3, 2, 1] and found(b, "") == [2, 1]
    for text, numbers in {
        "cat": [4, 2, 1], "cat -hat": [4, 2], "~hat ~dog": [3, 1], "*hat": [2, 1], "cat *hat": [2, 1], "-cat": [3], "cat nothing": [],
        "rating:q": [3], "-rating:safe": [4, 3], "artist:mei": [4], "mei": [4], "score:>0": [1], "score:0": [4, 3, 2], "id:<=2": [2, 1],
        "width:64": [4, 3, 2, 1], "width:>64": [], "order:old cat": [1, 2, 4], "source:none": [4, 2, 1], "source:example.com": [3],
        f"user:{me}": [4, 3, 2, 1], "user:nobody": [], f"fav:{bob.name}": [1], "date:>2100-01-01": [], "date:>=2020-01-01 dog": [3],
        "CAT": [4, 2, 1], "r*_h*": [2], "date:rubbish": [], "%": [], "' OR 1=1": [],
    }.items():
        assert found(b, text, me) == numbers, text
    assert found(b, "cat order:score", me)[0] == 1 and sorted(found(b, "order:random", me)) == [1, 2, 3, 4]
    ann.post("/settings/view", rating="explicit", hidden_tags="Dog")
    assert found(b, "", me) == [4, 2, 1] and found(b, "dog", me) == [3]
    assert [t["name"] for t in ann.c.get(f"/api/tags?q=hat&booru={b}").json()] == ["hat", "red_hat"]


def test_neighbours_and_pages(ann, guest):
    b = ann.booru()
    for i in range(1, 46):
        ann.upload(b, "even" if i % 2 == 0 else "odd")
    html = guest.get(f"/b/{b}/5?q=odd")
    assert f'rel="prev" href="/b/{b}/7?q=odd"' in html and f'rel="next" href="/b/{b}/3?q=odd"' in html
    assert guest.get(f"/b/{b}/posts").count("<img") == 42 and guest.get(f"/b/{b}?page=2").count("<img") == 3
    assert 'aria-current="page">2<' in guest.get(f"/b/{b}?page=2")


def test_tagging_by_two_people_at_once(ann, bob):
    b = ann.booru()
    path = ann.upload(b, "cat sleepy")
    ann.edit(path, "cat sleepy hat", "cat sleepy")
    bob.edit(path, "cat box", "cat sleepy")                       # from before ann's change
    assert load(path)[1] == ["box", "cat", "hat"]
    assert (count(b, "cat"), count(b, "sleepy"), count(b, "hat")) == (1, 0, 1)
    bob.edit(path, "", "cat hat box")
    assert load(path)[1] == ["tagme"]
    with SessionLocal() as db:
        last = db.scalar(select(TagChange).order_by(TagChange.id.desc()))
        assert last.added == "tagme" and sorted(last.removed.split()) == ["box", "cat", "hat"]
    ann.post(f"{path}/undo", change=last.id)
    assert load(path)[1] == ["box", "cat", "hat"]
    ann.post(f"{path}/lock", locked="true")
    assert bob.edit(path, "spam", "cat").status_code == 403
    assert ann.edit(path, "cat hat box artist:mei", "cat hat box").status_code == 303


def test_tag_kinds(ann, bob):
    b = ann.booru()
    path = ann.upload(b, "mei")
    bob.edit(path, "artist:mei", "mei")
    bob.edit(path, "character:mei", "artist:mei")                 # only moderators change a kind once it's set
    with SessionLocal() as db:
        kind = select(Tag.type).join(Booru, Tag.booru_id == Booru.id).where(Booru.name == b, Tag.name == "mei")
        assert db.scalar(kind) == "artist"
        ann.edit(path, "character:mei", "artist:mei")
        assert db.scalar(kind) == "character"
    ann.upload(b, "score:5", status=400)
    ann.upload(b, " ".join(f"t{i}" for i in range(201)), status=400)
    assert tags.clean_name(" ＣＡＴ_ears__ ") == "cat_ears" and tags.clean_name("-~*,") == ""


def test_newcomers_wait(ann, bob, guest):
    b = ann.booru(policy="review")
    path = bob.upload(b, "cat")
    post, _ = load(path)
    assert post.status == "held" and count(b, "cat") == 0 and found(b, "") == []
    guest.get(path, 404)
    assert guest.c.get(post.file_src).status_code == 404 and guest.c.get(post.thumb_src).status_code == 404
    assert bob.c.get(post.file_src).headers["cache-control"] == "private, no-store"
    bob.get(path)
    assert bob.post(f"{path}/approve").status_code == 403
    assert path in ann.get(f"/b/{b}/review") and '<span class="count">1<' in ann.get("/")
    ann.post(f"{path}/approve")
    assert count(b, "cat") == 1 and found(b, "cat") == [1]
    for _ in range(2):
        ann.post(f"{bob.upload(b)}/approve")
    assert load(bob.upload(b))[0].status == "live"                # known by now
    turned_down = Person().upload(b, "cat")
    ann.post(f"{turned_down}/remove", reason="Blurry")
    assert load(turned_down)[0].status == "removed" and count(b, "cat") == 1


def test_approved_only_and_bans(ann, bob):
    b = ann.booru(policy="approved")
    bob.upload(b, status=403)
    ann.post(f"/b/{b}/role", who=bob.name, role="approved")
    path = bob.upload(b)
    assert load(path)[0].status == "live"
    ann.post(f"/b/{b}/role", who=bob.name, role="banned")
    bob.upload(b, status=403)
    assert bob.edit(path, "x", "").status_code == 403 and bob.post(f"{path}/comment", text="hi").status_code == 403
    assert ann.post(f"/b/{b}/role", who=ann.name, role="").status_code == 400          # the last moderator
    assert bob.post(f"/b/{b}/role", who=bob.name, role="moderator").status_code == 403


def test_ratings(ann, bob, guest):
    b = ann.booru()
    path = ann.upload(b, "cat", "explicit")
    guest.get(path, 401)
    bob.get(path, 403)
    assert bob.post("/settings/view", rating="explicit").status_code == 400            # without saying they're an adult
    bob.wants("explicit")
    bob.get(path)
    assert path not in guest.get(f"/b/{b}/posts")
    safe = ann.booru(rating="safe")
    ann.upload(safe, rating="explicit", status=403)
    reviewed = ann.booru(policy="review")
    other = ann.upload(reviewed, "cat")
    assert bob.edit(other, "cat dog", "cat", rating="explicit").status_code == 403     # a stranger can't change it
    assert load(other)[0].rating == "safe" and load(other)[1] == ["cat"]


def test_forbidden_and_banned_pictures(admin, ann, bob):
    b, data = ann.booru(), picture()
    for word in ("loli", "artist:shota", "LOLICON"):
        bob.upload(b, word, status=403)
    path = bob.upload(b, "cat", data=data)
    assert bob.edit(path, "cat loli", "cat").status_code == 403 and load(path)[1] == ["cat"]
    assert bob.post(f"{path}/remove", ban="server").status_code == 303                 # removes, but can't ban
    path = bob.upload(b, data=data)
    ann.post(f"{path}/remove", ban="booru")
    bob.upload(b, data=data, status=403)
    elsewhere = bob.booru()
    second = bob.upload(elsewhere, data=data)
    admin.post(f"{second}/remove", ban="server", reason="No")
    bob.upload(elsewhere, data=data, status=403)


def test_reports(admin, ann, bob, guest):
    b = ann.booru()
    path = ann.upload(b)
    assert guest.post(f"{path}/report", kind="illegal", text="look <here>").status_code == 303
    assert guest.post(f"{path}/report", kind="nonsense").status_code == 400
    assert "look &lt;here&gt;" in ann.get("/reports") and "look &lt;here&gt;" in admin.get("/reports") and "look &lt;here&gt;" not in bob.get("/reports")
    with SessionLocal() as db:
        report = db.scalar(select(Report).order_by(Report.id.desc()))
    assert bob.post(f"/reports/{report.id}/close").status_code == 403
    ann.post(f"/reports/{report.id}/close")
    assert "look &lt;here&gt;" not in admin.get("/reports")


def test_comments(ann, bob, guest):
    b = ann.booru(policy="review")
    path = ann.upload(b)
    bob.post(f"{path}/comment", text="first!")
    assert "first!" in bob.get(path) and "first!" not in guest.get(path) and "first!" in ann.get(f"/b/{b}/review")
    with SessionLocal() as db:
        comment = db.scalar(select(Comment).order_by(Comment.id.desc()))
    assert bob.post(f"/comments/{comment.id}/approve").status_code == 403
    ann.post(f"/comments/{comment.id}/approve")
    bob.post(f"{path}/comment", text="second")
    html = guest.get(path)
    assert "first!" in html and "second" in html
    assert guest.post(f"{path}/comment", text="x").status_code == 303                  # to the log-in page
    ann.post(f"/comments/{comment.id}/remove")
    assert "first!" not in guest.get(path)


def test_accounts(admin, ann):
    guest = Person("guest")
    for name, password in (("ab", "short"), ("admin", "correct horse"), ("a b", "correct horse"), (ann.name, "correct horse"), ("xx1", "password")):
        assert guest.post("/register", username=name, password=password, agree="true").status_code == 400, name
    assert guest.post("/login", username=ann.name, password="wrong one").status_code == 400
    r = guest.post("/login", username=ann.name, password="correct horse", next="//evil.example")
    assert r.headers["location"] == "/"
    assert guest.c.post("/settings/profile", data={"csrf": "wrong"}).status_code == 403
    b = ann.booru()
    path = ann.upload(b)
    admin.post("/admin/person", who=ann.name, action="suspend")
    assert ann.c.get("/settings").status_code == 303
    admin.post("/admin/person", who=ann.name, action="restore")
    ann = guest
    ann.post("/login", username=load(path)[0].uploader.username, password="correct horse")
    ann.post("/settings/delete", password="correct horse")
    assert "deleted user" in admin.get(path)


def test_deleting_a_booru(ann, guest):
    b = ann.booru()
    post, _ = load(ann.upload(b, "cat"))
    assert ann.post(f"/b/{b}/delete", confirm="wrong").status_code == 400
    ann.post(f"/b/{b}/delete", confirm=b)
    guest.get(f"/b/{b}", 410)
    assert not files.path(post.sha256, post.ext).exists()
    assert ann.post("/new-booru", name=b, title="Again").status_code == 400
    with SessionLocal() as db:
        assert db.scalar(select(Post.status).where(Post.id == post.id)) == "removed"


def test_booru_settings(ann, bob, guest):
    b = ann.booru()
    r = ann.post(f"/b/{b}/settings", title="New <title>", description="d", rules="Be kind", accent="teal", max_rating="safe",
                 upload_policy="review", comment_policy="nobody", listed="true", files={"logo": ("l.png", picture(), "image/png")})
    assert r.status_code == 303
    html = guest.get(f"/b/{b}/about")
    assert "New &lt;title&gt;" in html and 'data-accent="teal"' in html and "Be kind" in html
    assert guest.c.get(re.search(r'"(/logo/\w+)"', html)[1]).status_code == 200
    assert bob.post(f"/b/{b}/settings", title="Mine").status_code == 403


def test_limits(ann, monkeypatch):
    b = ann.booru()
    monkeypatch.setattr(settings, "person_storage_mb", 0.0001)
    ann.upload(b, data=picture(size=(200, 200)), status=413)
    monkeypatch.setattr(settings, "upload_max_mb", 0)
    ann.upload(b, data=picture(size=(200, 200)), status=413)


def test_bulk_tags(ann, bob):
    b = ann.booru()
    for n in range(4):
        ann.upload(b, "cat" if n < 3 else "dog")
    ann.post(f"/b/{b}/2/lock", locked="true")
    page = f"/b/{b}/posts"
    assert 'class="pick"' in bob.get(page) and "Every post in this booru" not in bob.get(page)
    r = bob.post(f"/b/{b}/bulk-tags", page=page, changes="red artist:mei -cat", post=["1", "2", "3", "99"])
    assert r.status_code == 303
    flashed = bob.get(page)
    assert "Changed 2 posts." in flashed and "Post 2: A moderator has locked" in flashed
    assert load(f"/b/{b}/1")[1] == ["mei", "red"] and load(f"/b/{b}/2")[1] == ["cat"]
    assert bob.post(f"/b/{b}/bulk-tags", page=page, changes="red", post=["1"]).status_code == 303
    assert "already had it that way" in bob.get(page)
    bob.post(f"/b/{b}/bulk-tags", page=page, changes="x", which="search", q="red")
    assert "moderators can change every post in a search" in bob.get(page) and found(b, "x") == []
    for bad, says in (("", "Type the tags"), ("a -a", "both added and taken away"), ("score:5", "means something else")):
        bob.post(f"/b/{b}/bulk-tags", page=page, changes=bad, post=["1"])
        assert says in bob.get(page)
    ann.post(f"/b/{b}/bulk-tags", page=page, changes="-red seen", which="search", q="red")
    assert found(b, "red") == [] and found(b, "seen") == [3, 1]
    history = ann.get(f"/b/{b}/1/history")
    assert "seen" in history
    closed = ann.booru(policy="review")
    ann.upload(closed, "cat")
    assert 'class="pick"' not in bob.get(f"/b/{closed}/posts")
    bob.post(f"/b/{closed}/bulk-tags", page=page, changes="x", post=["1"])
    assert "wait for a moderator" in bob.get(f"/b/{closed}")


def test_post_counter(ann, bob, guest):
    b = ann.booru()
    for _ in range(3):
        ann.upload(b)
    front = guest.get(f"/b/{b}")
    assert '<p class="front-home"><a href="/">' in front and 'href="/boorus">Other boorus</a>' in front
    assert 'class="counter" role="img" aria-label="3 posts"' in front and "<span>3</span>" in front
    assert 'class="counter"' not in guest.get(f"/b/{b}?q=tagme")
    def digit(n, name=None):
        return ("digit", (name or f"{n}.gif", picture("GIF", (20, 40)), "image/gif"))
    assert bob.post(f"/b/{b}/counter", files=[digit(n) for n in range(10)]).status_code == 403
    assert "9 is missing" in ann.post(f"/b/{b}/counter", page=f"/b/{b}/settings", files=[digit(n) for n in range(9)]).text
    two = ann.post(f"/b/{b}/counter", page=f"/b/{b}/settings", files=[digit(n) for n in range(10)] + [digit(1, "one_1.gif")])
    assert "two pictures for 1" in two.text
    r = ann.post(f"/b/{b}/counter", page=f"/b/{b}/settings", files=[digit(n, f"counter_{n}.gif") for n in range(10)])
    assert r.status_code == 303
    front = guest.get(f"/b/{b}")
    assert '<p class="front-home"><a href="/">' in front and 'href="/boorus">Other boorus</a>' in front
    shown = re.findall(r'<img src="(/counter/[0-9a-f]{32}\.gif)" alt="">', front)
    assert len(shown) == 1 and guest.c.get(shown[0]).headers["content-type"] == "image/gif"
    assert guest.c.get("/counter/../../secret.gif").status_code == 404
    ann.post(f"/b/{b}/counter", page=f"/b/{b}/settings", drop="true")
    assert "<span>3</span>" in guest.get(f"/b/{b}")


def test_server_rating(admin, ann):
    from fedibooru import boorus as booru_rules
    start = settings.max_rating
    try:
        settings.max_rating = "explicit"
        b = ann.booru(rating="explicit")
        ann.upload(b, rating="explicit")
        assert ann.post("/admin/rating", page="/help", rating="safe").status_code == 403
        assert 'value="questionable" checked' not in admin.get("/admin/uploads")
        assert admin.post("/admin/rating", page="/admin", rating="questionable").status_code == 303
        assert "brought down to it" in admin.get("/admin") and settings.max_rating == "questionable"
        with SessionLocal() as db:
            assert db.scalar(select(Booru.max_rating).where(Booru.name == b)) == "questionable"
        assert "only takes posts rated up to" in ann.upload(b, rating="explicit", status=403)
        assert "set the highest rating on this server to questionable" in admin.get("/log")
        settings.max_rating = "safe"                          # as config.toml would have it after a restart
        with SessionLocal() as db:
            booru_rules.load_admin_settings(db)
        assert settings.max_rating == "questionable"
        admin.post("/admin/rating", page="/admin", rating="loud")
        assert settings.max_rating == "questionable"
    finally:
        with SessionLocal() as db:
            db.query(booru_rules.KeyValue).filter_by(key="max_rating").delete()
            db.commit()
        settings.max_rating = start


@pytest.mark.skipif(not files.ffmpeg(), reason="needs ffmpeg")
def test_sound_and_video(ann, tmp_path, monkeypatch):
    import subprocess
    def make(name, *args):
        out = tmp_path / name
        subprocess.run([files.ffmpeg(), "-v", "error", "-y", *args, str(out)], check=True, timeout=120)
        return out.read_bytes()
    mp4 = make("a.mp4", "-f", "lavfi", "-i", "testsrc=size=64x48:duration=2:rate=10", "-metadata", "location=+40.6892-074.0445/",
               "-metadata", "title=at home", "-c:v", "libx264", "-pix_fmt", "yuv420p")
    webm = make("b.webm", "-f", "lavfi", "-i", "testsrc=size=80x60:duration=1:rate=10", "-metadata", "title=secret place",
                "-c:v", "libvpx-vp9")
    mp3 = make("c.mp3", "-f", "lavfi", "-i", "sine=duration=1", "-c:a", "libmp3lame")
    assert b"loci" in mp4 and b"at home" in mp4 and b"secret place" in webm
    b = ann.booru()
    for data, name, kind in ((mp4, "a.mp4", "video/mp4"), (webm, "b.webm", "video/webm"), (mp3, "c.mp3", "audio/mpeg")):
        r = ann.post(f"/b/{b}/upload", tags="clip", rating="safe", files={"picture": (name, data, kind)})
        assert r.status_code == 303, r.text[-500:]
    with SessionLocal() as db:
        got = {p.ext: p for p in db.scalars(select(Post).join(Booru).where(Booru.name == b))}
    assert (got["mp4"].width, got["mp4"].height, got["webm"].width, got["mp3"].width) == (64, 48, 80, 0)
    stored = {ext: files.path(p.sha256, ext).read_bytes() for ext, p in got.items()}
    assert b"loci" not in stored["mp4"] and b"at home" not in stored["mp4"] and b"secret place" not in stored["webm"]
    probe = subprocess.run([files.ffmpeg(), "-v", "error", "-i", str(files.path(got["mp4"].sha256, "mp4")), "-f", "null", "-"],
                           capture_output=True, timeout=60)
    assert probe.returncode == 0 and not probe.stderr                     # it still plays, every frame
    mp3_tile = files.thumb_path(got["mp3"].sha256).read_bytes()
    assert mp3_tile == files._tile("mp3") and files.thumb_path(got["mp4"].sha256).read_bytes() != files._tile("video")
    page = ann.get(f"/b/{b}/{got['mp4'].number}")
    assert "<video src=" in page and "64 × 48" in page
    page = ann.get(f"/b/{b}/{got['mp3'].number}")
    assert "<audio src=" in page and "× 0" not in page
    assert 'class="rated-safe video"' in ann.get(f"/b/{b}/posts")
    r = ann.c.get(f"/file/{got['webm'].sha256}.webm")
    assert r.headers["content-type"] == "video/webm" and r.headers["x-content-type-options"] == "nosniff"
    assert "media-src" in r.headers["content-security-policy"] or "media-src" in ann.c.get("/").headers["content-security-policy"]
    junk = b"\x00\x00\x00\x18ftypisom" + bytes(500)
    assert "be played" in ann.upload(b, data=junk, status=400)
    other = make("d.mp4", "-f", "lavfi", "-i", "testsrc=size=32x32:duration=1:rate=10", "-c:v", "libx264", "-pix_fmt", "yuv420p")
    monkeypatch.setattr(files.shutil, "which", lambda name: None)    # a server without ffmpeg
    ann.upload(b, data=other)
    with SessionLocal() as db:
        last = db.scalar(select(Post).join(Booru).where(Booru.name == b).order_by(Post.id.desc()))
        assert last.ext == "mp4" and files.thumb_path(last.sha256).read_bytes() == files._tile("video")


def test_search_by_file(ann):
    b = ann.booru()
    for kind in ("PNG", "GIF", "JPEG", "PNG"):
        ann.upload(b, "cat", data=picture(kind))
    assert found(b, "file:png") == [4, 1] and found(b, "file:.PNG") == [4, 1]
    assert found(b, "file:jpeg") == found(b, "file:jpg") == [3]
    assert found(b, "file:png,gif") == [4, 2, 1] and found(b, "-file:png") == [3, 2]
    assert found(b, "file:picture cat") == [4, 3, 2, 1] and found(b, "file:video") == found(b, "file:sound") == []
    assert found(b, "file:exe") == []
    assert "can't be a tag" in ann.upload(b, "file:png", status=400).replace("&#39;", "'")
    assert "file:png" in ann.get("/help")


def test_forbidden_tags(admin, ann):
    from fedibooru import boorus as booru_rules
    from fedibooru.config import DEFAULTS, _parse
    start = settings.forbidden_tags
    try:
        assert _parse("forbidden_tags", ["a", "b c"], DEFAULTS["forbidden_tags"]) == "a b c"
        b = ann.booru()
        assert ann.upload(b, "cp art", status=403)
        assert ann.post("/admin/forbidden", page="/help", forbidden="").status_code == 403
        page = admin.get("/admin/uploads")
        assert "Taken off the usual list" not in page and "jailbait" in page
        admin.post("/admin/forbidden", page="/admin", forbidden=" ".join(t for t in tags.DEFAULT_FORBIDDEN if t != "cp") + " Gore_Pics,")
        page = admin.get("/admin/uploads").replace("&#39;", "'")
        assert "Added gore_pics. Took off cp." in page and "Taken off the usual list: cp." in page
        assert load(ann.upload(b, "cp art"))[1] == ["art", "cp"]
        assert ann.upload(b, "gore_pics", status=403) and ann.upload(b, "loli", status=403)
        assert "changed the forbidden tags: added gore_pics; took off cp" in admin.get("/log")
        settings.forbidden_tags = DEFAULTS["forbidden_tags"]          # as after a restart
        with SessionLocal() as db:
            booru_rules.load_admin_settings(db)
        assert "cp" not in tags.forbidden() and "gore_pics" in tags.forbidden()
        admin.post("/admin/forbidden", page="/admin", defaults="true")
        assert tags.forbidden() == frozenset(tags.DEFAULT_FORBIDDEN)
        assert "Taken off the usual list" not in admin.get("/admin/uploads")
    finally:
        with SessionLocal() as db:
            db.query(booru_rules.KeyValue).filter_by(key="forbidden_tags").delete()
            db.commit()
        settings.forbidden_tags = start


def test_aliases_and_implications(ann, bob, guest):
    b = ann.booru()
    page, rules = f"/b/{b}", f"/b/{b}/aliases"
    old = ann.upload(b, "kitty artist:mei")
    ann.upload(b, "dog")

    def rule(who, action, first="", second="", **more):
        who.post(rules, page=rules, action=action, first=first, second=second, **more)
        return who.get(rules).replace("&#39;", "'")

    assert 'name="first"' not in bob.get(rules) and "None yet" in guest.get(rules)
    assert "moderators" in rule(bob, "alias", "kitty", "cat")
    assert found(b, "cat") == []
    said = rule(ann, "alias", "kitty", "cat")
    assert "1 post was changed" in said and load(old)[1] == ["mei", "cat"] and count(b, "kitty") == 0
    assert found(b, "kitty") == [1] and found(b, "-kitty") == [2]
    assert "already an alias" in rule(ann, "alias", "kitty", "dog") and "alias for itself" in rule(ann, "alias", "x", "x")
    assert "Use “cat”" in rule(ann, "alias", "kitten_", "kitty")
    assert "Give one tag" in rule(ann, "alias", "a b", "c") and "forbidden" in rule(ann, "alias", "loli", "x")
    # implications, several steps deep
    assert "Saved." in rule(ann, "implication", "cat", "animal")
    assert load(old)[1] == ["mei", "animal", "cat"]
    rule(ann, "implication", "kitten", "kitty")                      # the alias is followed: kitten implies cat
    rule(ann, "implication", "animal", "living_thing")
    assert "go round in a circle" in rule(ann, "implication", "living_thing", "cat")
    assert "already implies" in rule(ann, "implication", "kitty", "animal")
    new = ann.upload(b, "kitten")
    assert load(new)[1] == ["animal", "cat", "kitten", "living_thing"]
    bob.edit(new, "kitten", "animal cat kitten living_thing")       # taking off what's implied doesn't stick
    assert load(new)[1] == ["animal", "cat", "kitten", "living_thing"]
    bob.edit(new, "Kitty hat", "animal cat kitten living_thing")    # the alias is followed when typed
    assert load(new)[1] == ["animal", "cat", "hat", "living_thing"]
    history = ann.get(f"{old}/history")
    assert "alias: kitty → cat" in history and "implication: cat → animal" in history and "implication: animal → living_thing" in history
    # a new alias moves the implications made on the old name
    rule(ann, "alias", "dog", "doggo")
    rule(ann, "implication", "puppy", "doggo")
    said = rule(ann, "alias", "doggo", "canine")
    assert load(f"/b/{b}/2")[1] == ["canine"] and "puppy" in said
    assert load(ann.upload(b, "puppy"))[1] == ["canine", "puppy"] and load(ann.upload(b, "dog"))[1] == ["canine"]
    # suggestions show an alias as old → new
    assert {"name": "canine", "type": "general", "count": 3, "alias": "doggo"} in ann.c.get(f"/api/tags?q=dogg&booru={b}").json()
    # taking away keeps the tags
    with SessionLocal() as db:
        alias = db.scalar(select(TagAlias).where(TagAlias.old_name == "kitty", TagAlias.booru_id == db.scalar(
            select(Booru.id).where(Booru.name == b))))
    assert "Taken away" in rule(ann, "unalias", rule=alias.id) and found(b, "kitty") == [] and found(b, "cat")
    log = ann.get("/log").replace("&#39;", "'")
    assert "made “kitty” an alias for “cat”, changing 1 post" in log and "took away the alias" in log


def test_front_page_and_recent_comments(ann, bob, guest):
    b = ann.booru()
    safe = ann.upload(b, "cat")
    rude = ann.upload(b, "dog", rating="explicit")
    front = guest.get(f"/b/{b}")
    assert '<p class="front-home"><a href="/">' in front and 'href="/boorus">Other boorus</a>' in front
    assert 'class="front"' in front and '<header class="site' not in front
    assert f'<form class="front-search" action="/b/{b}/posts"' in front and 'aria-label="2 posts"' in front
    assert f'href="/b/{b}/comments"' in front and "Log in" in front
    assert f'href="/u/{bob.name}"' in bob.get(f"/b/{b}") and f'href="/b/{b}/review"' in ann.get(f"/b/{b}")
    assert guest.get(f"/b/{b}?q=cat").count('title="Post ') == 1 == guest.get(f"/b/{b}/posts?q=cat").count('title="Post ')
    assert f'action="/b/{b}/posts"' in guest.get(f"/b/{b}/tags")           # the header search goes to the catalog
    bob.post(f"{safe}/comment", page=safe, text="Lovely cat")
    bob.post(f"{rude}/comment", page=rude, text="Rude dog")
    seen = guest.get(f"/b/{b}/comments")
    assert "Lovely cat" in seen and "Rude dog" not in seen                   # not on posts they can't see
    ann.wants("explicit")
    assert "Rude dog" in ann.get(f"/b/{b}/comments")


def test_booru_css(ann, bob, guest):
    b = ann.booru()
    settings_page = f"/b/{b}/settings"
    assert f"/b/{b}/style.css" not in guest.get(f"/b/{b}")
    good = ".counter img { background: light-dark(transparent, #fff); }\r\n.front-title { color: red; }"
    assert bob.post(f"/b/{b}/css", css=good).status_code == 403
    ann.post(f"/b/{b}/css", page=settings_page, css=good)
    front = guest.get(f"/b/{b}")
    assert '<p class="front-home"><a href="/">' in front and 'href="/boorus">Other boorus</a>' in front
    link = re.search(rf'href="(/b/{b}/style\.css\?v=\w+)"', front).group(1)
    assert link in guest.get(f"/b/{b}/posts") and link in guest.get(f"/b/{b}/tags")
    style = guest.c.get(link)
    assert style.headers["content-type"].startswith("text/css") and style.text == good.replace("\r\n", "\n")
    for bad in ("a { background: url(https://example.com/x.png) }", "a { background: URL( //x ) }", "@import 'x.css';",
                "a { background: \\75 rl(x) }", "a { background-image: image-set('x.png' 1x) }", "</style><script>"):
        ann.post(f"/b/{b}/css", page=settings_page, css="b { color: blue }\n" + bad)
        said = ann.get(settings_page).replace("&#39;", "'").replace("&lt;", "<")
        assert "Line 2 has" in said and "can't load anything" in said, bad
        assert "b { color: blue }" in said                               # what they typed is kept to fix
    assert guest.c.get(link).text == good.replace("\r\n", "\n")
    assert guest.c.get(f"/b/nosuchbooru/style.css").status_code == 404
    ann.post(f"/b/{b}/css", page=settings_page, css="  ")
    assert f"/b/{b}/style.css" not in guest.get(f"/b/{b}") and "took away the CSS" in guest.get("/log")


def test_themes_and_accents(ann, guest):
    from fedibooru import themes
    b = ann.booru()
    ann.post(f"/b/{b}/settings", page=f"/b/{b}/settings", title="Red", accent="red", max_rating="safe", upload_policy="anyone",
             comment_policy="anyone", listed="true")
    ann.post(f"/b/{b}/css", page=f"/b/{b}/settings", css="h1 { color: red }")
    assert '<html lang="en" data-theme="auto" data-accent="red">' in guest.get(f"/b/{b}")
    # visitors: cookies, and the old light/dark cookie still counts
    guest.c.cookies.set("mode", "dark")
    assert 'data-theme="dark"' in guest.get("/help")
    guest.post("/theme", page="/help", theme="terminal", accent="#D23F8F", accent_was="14548f", back="/help")
    page = guest.get("/help")
    assert 'data-theme="terminal"' in page and '<link rel="stylesheet" href="/accent/d23f8f.css">' in page
    guest.post("/theme", page="/help", theme="terminal", accent="#d23f8f", accent_was="d23f8f")   # unchanged
    assert "/accent/d23f8f.css" in guest.get("/help")
    guest.post("/theme", page="/help", theme="light", accent="#d23f8f", accent_was="d23f8f", accent_reset="true")
    assert "/accent/" not in guest.get("/help") and 'data-theme="light"' in guest.get("/help")
    assert guest.post("/theme", page="/help", theme="neon").status_code == 400
    # people with accounts: saved on the account, from the settings page
    ann.post("/theme", page="/settings", theme="paper", accent="custom", accent_custom="#13908F", own_look="false")
    with SessionLocal() as db:
        me = db.scalar(select(User).where(User.username == ann.name))
        assert (me.theme, me.accent, me.own_look) == ("paper", "13908f", False)
    front = ann.get(f"/b/{b}")
    assert 'data-accent="red"' in front and f"/b/{b}/style.css" in front
    assert front.index(f"/b/{b}/style.css") < front.index("/accent/13908f.css")         # their own accent wins
    ann.post("/theme", page="/settings", theme="paper", accent="theme", own_look="true")
    front = ann.get(f"/b/{b}")
    assert "data-accent" not in front and f"/b/{b}/style.css" not in front and "/accent/" not in front
    assert 'value="true" checked' in ann.get("/settings")
    # the accent stylesheet keeps links readable on every theme
    css = guest.c.get("/accent/ffff66.css")
    assert css.status_code == 200 and css.headers["content-type"].startswith("text/css")
    light = re.search(r"\[data-theme=light\], \[data-theme=paper\] \{ --accent: (#\w+)", css.text).group(1)
    assert all(themes.contrast(light, bg) >= 4.5 for bg in themes.LIGHT_BACKGROUNDS)
    assert guest.c.get("/accent/FFFF66.css").status_code == 404 and guest.c.get("/accent/nope.css").status_code == 404


def test_booru_address_is_shown(ann, guest):
    b = ann.booru()
    shown = guest.get(f"/b/{b}/posts")
    assert f'<code data-copy title="Click to copy">!{b}@testserver</code>' in shown and "Mastodon" not in shown
    front = guest.get(f"/b/{b}")                                      # the front page keeps to the essentials
    assert "data-copy" not in front and "/follow" not in front and 'href="/help"' not in front.split("<footer")[0]
    ann.post(f"/b/{b}/settings", page=f"/b/{b}/settings", title="Giko Booru", description=" giko booru ", max_rating="safe",
             upload_policy="anyone", comment_policy="anyone", listed="true")
    assert "<p> giko booru </p>" not in guest.get(f"/b/{b}/posts")      # only the title again: not shown twice
    ann.post(f"/b/{b}/settings", page=f"/b/{b}/settings", title="Giko Booru", description="Cats from the old boards",
             max_rating="safe", upload_policy="anyone", comment_policy="anyone", listed="true")
    assert "<p>Cats from the old boards</p>" in guest.get(f"/b/{b}/posts")


def test_random_and_feeds(ann, guest):
    b = ann.booru()
    for t in ("cat", "cat", "dog"):
        ann.upload(b, t)
    ann.upload(b, "cat", rating="explicit")
    for _ in range(5):
        where = guest.c.get(f"/b/{b}/random?q=cat").headers["location"]
        assert re.fullmatch(rf"/b/{b}/[12]\?q=cat", where)              # never the explicit one, for a visitor
    assert guest.c.get(f"/b/{b}/random?q=nothing").status_code == 404 and guest.c.get("/random").status_code == 303
    listing = guest.get(f"/b/{b}/posts?q=cat")
    assert f'href="/b/{b}/random?q=cat">Random post' in listing and f'href="/b/{b}/feed.atom?q=cat"' in listing
    feed = guest.c.get(f"/b/{b}/feed.atom?q=cat")
    assert feed.headers["content-type"].startswith("application/atom+xml")
    assert feed.text.count("<entry>") == 2 and '<category term="cat" />' in feed.text and "&lt;img src=" in feed.text
    assert guest.c.get("/feed.atom").text.startswith('<?xml version="1.0" encoding="utf-8"?>\n<feed xmlns="http://www.w3.org/2005/Atom">')


def test_statistics(ann, bob, guest):
    b = ann.booru()
    ann.upload(b, "cat artist:mei")
    ann.upload(b, "cat")
    bob.upload(b, "dog")
    page = guest.get(f"/b/{b}/stats")
    assert "3 safe" in page and "Top uploaders" in page and "Top artist tags" in page and "<meter" in page
    assert page.index(ann.name) < page.index(bob.name)                      # most uploads first
    assert "Boorus" in guest.get("/stats") and f'href="/b/{b}/stats"' in guest.get(f"/b/{b}/about")


def test_tag_wiki_and_related_tags(ann, bob, guest):
    b = ann.booru()
    for t in ("cat ears tail", "cat ears", "cat hat", "dog"):
        ann.upload(b, t)
    page = guest.get(f"/b/{b}/wiki/cat")
    assert "Nobody has written about this tag yet" in page and "Related tags" in page and "ears" in page
    assert f'href="/b/{b}/posts?q=cat">3 posts</a>' in page
    assert page.index(">ears<") < page.index(">hat<")                      # the most used together first
    assert guest.c.post(f"/b/{b}/wiki/cat", data={"text": "x"}).status_code in (303, 403)
    bob.post(f"/b/{b}/wiki/cat", page=f"/b/{b}/wiki/cat?edit=true", text="A small furry animal. See also [[dog]].", note="first")
    page = guest.get(f"/b/{b}/wiki/cat")
    assert "A small furry animal" in page and f'href="/b/{b}/wiki/dog"' in page
    assert "A small furry animal" in guest.get(f"/b/{b}/posts?q=cat")      # shown above the search
    bob.post(f"/b/{b}/wiki/cat", page=f"/b/{b}/wiki/cat?edit=true", text="A cat.")
    history = guest.get(f"/b/{b}/wiki/cat/history")
    assert history.count('href="?version=') == 2 and "first" in history
    ann.post(f"/b/{b}/aliases", page=f"/b/{b}/aliases", action="alias", first="kitty", second="cat")
    assert guest.c.get(f"/b/{b}/wiki/kitty").headers["location"] == f"/b/{b}/wiki/cat"
    assert [t["name"] for t in guest.c.get(f"/api/related?booru={b}&tags=cat").json()][:1] == ["ears"]
    assert guest.c.get(f"/api/related?booru={b}&tags=nothing").json() == []


def test_pools_and_parents(ann, bob, guest):
    b = ann.booru()
    for t in ("page", "page", "page", "variation"):
        ann.upload(b, t)
    bob.post(f"/b/{b}/2/pool", page=f"/b/{b}/2", new="Comic")
    pool_id = int(re.search(rf"/b/{b}/pools/(\d+)", bob.get(f"/b/{b}/pools")).group(1))
    bob.post(f"/b/{b}/1/pool", page=f"/b/{b}/1", pool=str(pool_id))
    page = guest.get(f"/b/{b}/pools/{pool_id}")
    assert page.index(f'href="/b/{b}/2"') < page.index(f'href="/b/{b}/1"')                # in the order added
    bob.post(f"/b/{b}/pools/{pool_id}", page=f"/b/{b}/pools/{pool_id}", name="Comic", description="", order="1 2 3")
    one = guest.get(f"/b/{b}/2")
    assert f'<a href="/b/{b}/1">‹ Previous</a>' in one and f'<a href="/b/{b}/3">Next ›</a>' in one
    assert found(b, f"pool:{pool_id}") == [3, 2, 1] and found(b, "pool:none") == [4]
    bob.post(f"/b/{b}/3/pool", page=f"/b/{b}/3", pool=str(pool_id), action="remove")
    assert found(b, f"pool:{pool_id}") == [2, 1]
    assert bob.post(f"/b/{b}/pools/{pool_id}", page=f"/b/{b}/pools/{pool_id}", delete="true").status_code == 403
    # parents and children
    bob.post(f"/b/{b}/4/parent", page=f"/b/{b}/4", parent="1")
    assert "This post has a parent" in guest.get(f"/b/{b}/4") and "Child posts" in guest.get(f"/b/{b}/1")
    assert found(b, "parent:1") == [4, 1] and found(b, "child:any") == [1] and found(b, "parent:any") == [4]
    r = bob.post(f"/b/{b}/1/parent", page=f"/b/{b}/1", parent="4")
    assert r.status_code == 400 and "already one of this post" in r.text.replace("&#39;", "'")
    assert bob.post(f"/b/{b}/4/parent", page=f"/b/{b}/4", parent="99").status_code == 404
    bob.post(f"/b/{b}/4/parent", page=f"/b/{b}/4", parent="")
    assert found(b, "parent:any") == [] and "no longer a child of post 1" in guest.get(f"/b/{b}/4/history")
    ann.post(f"/b/{b}/pools/{pool_id}", page=f"/b/{b}/pools/{pool_id}", delete="true")
    assert "No pools yet" in guest.get(f"/b/{b}/pools") and found(b, "page") == [3, 2, 1]


def test_danbooru_api(ann, guest):
    import base64
    b = ann.booru()
    ann.upload(b, "cat artist:mei series:giko")
    ann.upload(b, "cat", rating="explicit")
    third = ann.upload(b, "dog")
    ann.post(f"{third}/parent", page=third, parent="1")
    ann.post(f"/b/{b}/1/pool", page=f"/b/{b}/1", new="Set")
    posts_ = guest.c.get(f"/b/{b}/posts.json?tags=cat").json()
    assert len(posts_) == 1 and posts_[0]["id"] == 1 and posts_[0]["rating"] == "g"
    p = posts_[0]
    assert (p["tag_string_artist"], p["tag_string_copyright"], p["tag_string_general"]) == ("mei", "giko", "cat")
    assert p["has_children"] and p["pool_string"].startswith("pool:") and len(p["md5"]) == 32
    assert p["file_url"].startswith("http://testserver/file/") and p["preview_file_url"].startswith("http://testserver/")
    assert guest.c.get(f"/b/{b}/posts/3.json").json()["parent_id"] == 1
    assert guest.c.get(f"/b/{b}/posts/2.json").status_code == 404                  # explicit: not for visitors
    assert guest.c.get(f"/b/{b}/posts.json?tags=md5:{p['md5']}").json()[0]["id"] == 1
    assert guest.c.get(f"/b/{b}/counts/posts.json?tags=rating:g").json() == {"counts": {"posts": 2}}
    assert [x["id"] for x in guest.c.get(f"/b/{b}/posts.json?page=b3").json()] == [1]
    tags_ = guest.c.get(f"/b/{b}/tags.json?search[name_matches]=*i*&search[order]=name").json()
    assert [(t["name"], t["category"]) for t in tags_] == [("giko", 3), ("mei", 1)]
    pool = guest.c.get(f"/b/{b}/pools.json").json()[0]
    assert pool["name"] == "Set" and pool["post_ids"] == [1]
    assert guest.c.get(f"/b/{b}/pools/{pool['id']}.json").json()["post_count"] == 1
    # a key shows what its owner chose to see
    ann.wants("explicit")
    ann.post("/settings/api-key", page="/settings")
    key = re.search(r"Your new API key is (\S+) ", ann.get("/settings")).group(1)
    assert len(guest.c.get(f"/b/{b}/posts.json?login={ann.name}&api_key={key}").json()) == 3
    basic = {"Authorization": "Basic " + base64.b64encode(f"{ann.name}:{key}".encode()).decode()}
    assert len(guest.c.get(f"/b/{b}/posts.json?tags=rating:e", headers=basic).json()) == 1
    assert guest.c.get(f"/b/{b}/posts.json?login={ann.name}&api_key=wrong").status_code == 401
    ann.post("/settings/api-key", page="/settings", action="remove")
    assert guest.c.get(f"/b/{b}/posts.json?login={ann.name}&api_key={key}").status_code == 401
    assert guest.c.get("/posts.json").status_code == 200 and guest.c.get("/tags.json").status_code == 200


def test_votes(ann, bob, guest):
    b = ann.booru()
    ann.upload(b, "cat")
    ann.upload(b, "dog")
    bob.post(f"/b/{b}/1/vote", page=f"/b/{b}/1", value="1")
    ann.post(f"/b/{b}/2/vote", page=f"/b/{b}/2", value="1")
    bob.post(f"/b/{b}/2/vote", page=f"/b/{b}/2", value="1")
    ann.post(f"/b/{b}/1/vote", page=f"/b/{b}/1", value="-1")
    assert found(b, "order:score") == [2, 1] and found(b, "score:2") == [2] and found(b, "downvotes:1") == [1]
    page = bob.get(f"/b/{b}/1")
    assert 'aria-pressed="true" title="Vote up"' in page and "(+1 / −1)" in page
    bob.post(f"/b/{b}/1/vote", page=f"/b/{b}/1", value="0")              # taking a vote back
    assert found(b, "score:-1") == [1]
    bob.post(f"/b/{b}/1/favourite", page=f"/b/{b}/1")                      # a favourite isn't a vote
    assert found(b, "score:-1") == [1] and found(b, "favcount:1") == [1] and found(b, "order:favcount")[0] == 1
    assert guest.c.post(f"/b/{b}/1/vote", data={"value": "1"}).status_code in (303, 403)
    assert found(b, "score:-1") == [1]
    assert bob.post(f"/b/{b}/1/vote", page=f"/b/{b}/1", value="5").status_code == 400


def test_flags(ann, bob, guest):
    b = ann.booru()
    ann.upload(b, "cat")
    ann.upload(b, "cat copy")
    assert bob.post(f"/b/{b}/2/flag", page=f"/b/{b}/2/flag", reason="").status_code == 400
    bob.post(f"/b/{b}/2/flag", page=f"/b/{b}/2/flag", reason="A worse copy of post 1")
    assert bob.post(f"/b/{b}/2/flag", page=f"/b/{b}/2/flag", reason="Again, again").status_code == 400
    page = guest.get(f"/b/{b}/2")
    assert "Flagged for removal" in page and "A worse copy of post 1" in page and "Keep it" not in page
    assert "Keep it" in ann.get(f"/b/{b}/2") and "1 flagged post" in ann.get(f"/b/{b}/review")
    assert found(b, "status:flagged") == [2] and "A worse copy" in guest.get(f"/b/{b}/flags")
    assert bob.post(f"/b/{b}/2/flags", page=f"/b/{b}/2", action="keep").status_code == 403
    ann.post(f"/b/{b}/2/flags", page=f"/b/{b}/2", action="keep")
    assert found(b, "status:flagged") == [] and "A moderator kept this post" in bob.get(f"/b/{b}/2/flag")
    bob.post(f"/b/{b}/2/flag", page=f"/b/{b}/2/flag", reason="Still a worse copy")
    ann.post(f"/b/{b}/2/flags", page=f"/b/{b}/2", action="remove", note="Duplicate")
    assert found(b, "cat") == [1] and found(b, "status:flagged") == []
    closed = guest.get(f"/b/{b}/flags?closed=true")
    assert closed.count("Removed") == 1 and closed.count("Kept") == 1


def test_api_writing(ann, bob, guest):
    import base64
    b = ann.booru()
    ann.upload(b, "cat")
    bob.post("/settings/api-key", page="/settings")
    key = re.search(r"Your new API key is (\S+) ", bob.get("/settings")).group(1)
    c, auth = guest.c, {"login": bob.name, "api_key": key}
    r = c.post(f"/b/{b}/posts.json", data={"post[tag_string]": "x"})
    assert r.status_code == 401 and r.json()["success"] is False
    r = c.post(f"/b/{b}/posts.json", params=auth, data={"post[tag_string]": "bird artist:mei", "post[rating]": "g"},
               files={"post[file]": ("x.png", picture(), "image/png")})
    assert r.status_code == 201 and r.json()["tag_string"] == "bird mei" and r.json()["tag_string_artist"] == "mei"
    n = r.json()["id"]
    r = c.put(f"/b/{b}/posts/{n}.json", params=auth, json={"post": {"tag_string": "bird mei flying", "source": "https://example.com/a"}})
    assert (r.json()["tag_string_artist"], r.json()["tag_string_general"], r.json()["source"]) == ("mei", "bird flying", "https://example.com/a")
    r = c.patch(f"/b/{b}/posts/{n}.json", params=auth, data={"post[tag_string]": "bird", "post[old_tag_string]": "bird flying"})
    assert r.json()["tag_string"] == "bird mei"                              # only what they took out goes
    basic = {"Authorization": "Basic " + base64.b64encode(f"{bob.name}:{key}".encode()).decode()}
    assert c.post(f"/b/{b}/posts/1/votes.json?score=1", headers=basic).json()["post_score"] == 1
    assert c.delete(f"/b/{b}/posts/1/votes.json", headers=basic).json()["post_score"] == 0
    assert c.post(f"/b/{b}/favorites.json", params=auth, data={"post_id": "1"}).json()["fav_count"] == 1
    assert c.delete(f"/b/{b}/favorites/1.json", params=auth).json() == {"success": True} and found(b, "favcount:0") == [2, 1]
    assert c.post(f"/b/{b}/comments.json", params=auth, json={"comment": {"post_id": 1, "body": "Nice cat"}}).status_code == 201
    assert "Nice cat" in guest.get(f"/b/{b}/1")
    flag = c.post(f"/b/{b}/post_flags.json", params=auth, data={"post_flag[post_id]": "1", "post_flag[reason]": "Blurry"}).json()
    assert flag["status"] == "pending" and c.get(f"/b/{b}/post_flags.json").json()[0]["reason"] == "Blurry"
    assert c.get(f"/b/{b}/posts/1.json").json()["is_flagged"] is True
    pool = c.post(f"/b/{b}/pools.json", params=auth, json={"pool": {"name": "Birds", "post_ids": [n, 1]}}).json()
    assert pool["post_ids"] == [n, 1]
    assert c.put(f"/b/{b}/pools/{pool['id']}.json", params=auth, data={"pool[post_ids_string]": "1"}).json()["post_ids"] == [1]
    r = c.delete(f"/b/{b}/posts/1.json", params=auth)                     # not theirs
    assert r.status_code == 403 and "Only the uploader" in r.json()["message"]
    assert c.delete(f"/b/{b}/posts/{n}.json", params=auth).json() == {"success": True} and found(b, "bird") == []


def test_admin_settings_and_page_sizes(admin, ann, bob):
    from fedibooru.config import settings
    b = ann.booru()
    for _ in range(5):
        ann.upload(b, "cat")
    page = admin.get("/admin")
    assert 'id="pages"' in page and 'name="posts_per_page" value="42"' in page and "Go back to config.toml" not in page
    assert bob.post("/admin/settings/pages", page="/", posts_per_page="5", comments_per_page="5").status_code == 403
    try:
        admin.post("/admin/settings/pages", page="/admin", posts_per_page="2", comments_per_page="30")
        catalog = ann.get(f"/b/{b}/posts")
        assert catalog.count('loading="lazy"') == 2 and "page=3" in catalog
        assert "Go back to config.toml" in admin.get("/admin") and "posts on a page of search results from 42 to 2" in admin.get("/log")
        r = admin.post("/admin/settings/pages", page="/admin", posts_per_page="0", comments_per_page="30")
        assert r.status_code == 400 and "from 1 to 500" in r.text and settings.posts_per_page == 2

        ann.post(f"/b/{b}/settings", page=f"/b/{b}/settings", title="T", max_rating="safe", upload_policy="anyone",
                 comment_policy="anyone", listed="true", remote_votes="true", posts_per_page="4")      # the booru's own
        assert ann.get(f"/b/{b}/posts").count('loading="lazy"') == 4 and 'value="4"' in ann.get(f"/b/{b}/settings")
        r = ann.post(f"/b/{b}/settings", page=f"/b/{b}/settings", title="T", max_rating="safe", upload_policy="anyone",
                     comment_policy="anyone", listed="true", remote_votes="true", posts_per_page="9999")
        assert r.status_code == 400
        ann.post(f"/b/{b}/settings", page=f"/b/{b}/settings", title="T", max_rating="safe", upload_policy="anyone",
                 comment_policy="anyone", listed="true", remote_votes="true", posts_per_page="", page_size_sent="true")
        assert ann.get(f"/b/{b}/posts").count('loading="lazy"') == 2                                # the server's again

        limits = {f"limit_{k}": "100" for k in ("uploads", "comments", "tag_changes", "wiki_edits", "votes", "flags", "reports", "signups", "messages")}
        admin.post("/admin/settings/limits", page="/admin", **{**limits, "limit_uploads": "1"})
        bob.upload(b, "dog")
        bob.upload(b, "dog", status=429)
        admin.post("/admin/settings/joining", page="/admin", booru_creation="admins", boorus_per_day="3")
        admin.post("/admin/settings/emergency", page="/admin", hold_new_days="0", notice="")
        assert not settings.open_signups and settings.booru_creation == "admins"
        r = bob.post("/new-booru", name="nope", title="Nope", upload_policy="anyone", max_rating="safe")
        assert r.status_code == 403
        admin.post("/admin/settings/site", page="/admin", name="Giko Booru Net", contact="")
        assert "Giko Booru Net" in bob.get("/")
    finally:
        for section in ("emergency", "site", "joining", "pages", "limits"):
            admin.post(f"/admin/settings/{section}", page="/admin", action="reset")
    assert settings.posts_per_page == 42 and settings.open_signups and settings.name == "Fedibooru"
    from fedibooru import ratelimit
    assert ratelimit.uploads.limit == settings.limit_uploads


EMERGENCY_OFF = dict(open_signups="true", hold_new_days="0", notice="")


def test_site_emergency_switches(admin, ann, bob, guest):
    from fedibooru.config import settings
    b = ann.booru()
    ann.upload(b, "cat")
    try:
        admin.post("/admin/settings/emergency", page="/admin", **{**EMERGENCY_OFF, "read_only": "true", "notice": "Cleaning up spam."})
        page = guest.get("/")
        assert "This server is read-only for now." in page and "Cleaning up spam." in page
        r = bob.post(f"/b/{b}/upload", tags="dog", rating="safe", files={"picture": ("x.png", picture(), "image/png")})
        assert r.status_code == 503 and "read-only" in r.text
        assert bob.post(f"/b/{b}/1/comment", text="hi").status_code == 503
        assert bob.post(f"/b/{b}/1/vote", value="1").status_code == 503
        assert bob.post("/new-booru", name="later", title="Later", upload_policy="anyone", max_rating="safe").status_code == 503
        ann.upload(b, "cat")                                          # its moderator still can
        assert guest.c.post(f"/b/{b}/1/report", data={"csrf": csrf_of(guest.c.get("/help").text), "kind": "other",
                                                         "text": "x"}).status_code == 303           # reports still work

        admin.post("/admin/settings/emergency", page="/admin", **{**EMERGENCY_OFF, "hold_new_days": "7"})
        assert "read-only" not in guest.get("/")
        bob.upload(b, "dog")                                          # in a booru anyone can post to, but bob is new
        assert found(b, "dog") == [] and "1" in ann.get(f"/b/{b}/review")
        bob.post(f"/b/{b}/1/comment", text="Nice")
        assert "Nice" not in guest.get(f"/b/{b}/1")

        admin.post("/admin/settings/emergency", page="/admin", **{**EMERGENCY_OFF, "open_signups": "", "federation_paused": "true"})
        assert not settings.open_signups and "Sign up" not in guest.get("/")
        r = guest.c.post("/inbox", content=b"{}", headers={"Content-Type": "application/activity+json"})
        assert r.status_code == 503 and r.headers["retry-after"] == "3600"
        assert "pause federation from off to on" in admin.get("/log")
    finally:
        admin.post("/admin/settings/emergency", page="/admin", action="reset")
    assert not settings.read_only and settings.open_signups and not settings.federation_paused and settings.hold_new_days == 0


def test_booru_switches(ann, bob, guest):
    b = ann.booru()
    ann.upload(b, "cat")
    bob.post(f"/b/{b}/switches", page=f"/b/{b}/settings", uploads_paused="true")
    assert found(b, "") == [1]                                        # bob isn't a moderator: nothing changed
    ann.post(f"/b/{b}/switches", page=f"/b/{b}/settings", uploads_paused="true", comments_paused="true", notice="Back soon.")
    page = guest.get(f"/b/{b}")
    assert "Uploads, tag changes and comments are paused for now." in page and "Back soon." in page
    r = bob.post(f"/b/{b}/upload", tags="dog", rating="safe", files={"picture": ("x.png", picture(), "image/png")})
    assert r.status_code == 503 and "paused" in r.text
    assert bob.post(f"/b/{b}/1/edit", tags="cat hat", before="cat").status_code == 503
    assert bob.post(f"/b/{b}/1/comment", text="hi").status_code == 503
    ann.upload(b, "cat")                                              # moderators go on
    ann.post(f"/b/{b}/switches", page=f"/b/{b}/settings", hold_all="true")
    assert "paused" not in guest.get(f"/b/{b}")
    ann.post(f"/b/{b}/role", page=f"/b/{b}/settings", who=bob.name, role="approved")
    bob.upload(b, "dog")                                              # usually trusted, but held now
    assert found(b, "dog") == []
    ann.upload(b, "bird")
    assert found(b, "bird") == [4]
    assert "turned on: pause uploads and tag changes" in guest.get("/log")
    ann.post(f"/b/{b}/switches", page=f"/b/{b}/settings")
    bob.upload(b, "dog")
    assert found(b, "dog") == [5]


def test_new_accounts(admin, ann, bob):
    b = ann.booru()
    newcomers = dict(new_account_hours="24", new_limit_uploads="2", new_limit_comments="1", new_limit_messages="5")
    try:
        admin.post("/admin/settings/newcomers", page="/admin", **newcomers)
        bob.upload(b, "cat")
        bob.upload(b, "cat")
        bob.upload(b, "cat", status=429)                              # the new-account limit
        r = bob.post(f"/b/{b}/1/comment", text="See https://spam.example/buy")
        assert r.status_code == 403 and "New accounts can't post links" in r.text.replace("&#39;", "'")
        r = bob.post(f"/b/{b}/1/comment", text="cheap pills at pills.com")
        assert r.status_code == 403
        assert bob.post(f"/b/{b}/1/comment", text="A fine cat").status_code == 303
        assert bob.post(f"/b/{b}/1/comment", text="Another").status_code == 429
        assert bob.post("/settings/profile", page="/settings", display_name="Bob", bio="www.spam.example").status_code == 403
        assert bob.post(f"/b/{b}/wiki/cat", page=f"/b/{b}/wiki/cat?edit=true", text="See https://x.example").status_code == 403
        ann.post(f"/b/{b}/wiki/cat", page=f"/b/{b}/wiki/cat?edit=true", text="See https://x.example")   # a moderator here
        assert bob.post(f"/b/{b}/wiki/cat", page=f"/b/{b}/wiki/cat?edit=true", text="A cat. See https://x.example").status_code == 303
        ann.post(f"/b/{b}/1/comment", text="https://fine.example")       # moderators aren't held to it
        assert "https://fine.example" in ann.get(f"/b/{b}/1")
        admin.post("/admin/settings/newcomers", page="/admin", **newcomers, new_account_links="true")
        assert bob.post("/settings/profile", page="/settings", display_name="Bob", bio="www.bob.example").status_code == 303
    finally:
        admin.post("/admin/settings/newcomers", page="/admin", action="reset")


def spam_from(bob, b):
    """What a spammer leaves in booru b: posts, a comment, tag changes, a wiki page, a pool, a vote and a flag."""
    bob.upload(b, "spam")
    bob.upload(b, "spam")
    bob.post(f"/b/{b}/1/comment", text="buy now")
    bob.post(f"/b/{b}/1/edit", tags="cat spam_link", before="cat", rating="explicit")
    bob.post(f"/b/{b}/wiki/cat", page=f"/b/{b}/wiki/cat?edit=true", text="Spam spam")
    bob.post(f"/b/{b}/1/pool", new="Spam pool")
    bob.post(f"/b/{b}/1/vote", value="-1")
    bob.post(f"/b/{b}/1/flag", page=f"/b/{b}/1/flag", reason="I want it gone")


def test_cleanup_in_a_booru(ann, bob, guest):
    b = ann.booru()
    ann.upload(b, "cat")
    ann.post(f"/b/{b}/wiki/cat", page=f"/b/{b}/wiki/cat?edit=true", text="A cat.")
    spam_from(bob, b)
    assert bob.get(f"/b/{b}/cleanup?who={bob.name}", status=403)
    preview = ann.get(f"/b/{b}/cleanup?who={bob.name}")
    for words in ("2 posts", "1 comment", "1 tag change", "1 wiki page", "1 pool", "1 vote", "1 open flag", "Ban them from this booru"):
        assert words in preview, words
    assert found(b, "spam") == [3, 2]                                 # nothing done yet
    ann.post(f"/b/{b}/cleanup?who={bob.name}", page=f"/b/{b}/cleanup?who={bob.name}", reason="Spam", stop_them="true")
    assert found(b, "") == [1] and found(b, "spam_link") == [] and found(b, "cat rating:safe") == [1]
    post = guest.get(f"/b/{b}/1")
    assert "buy now" not in post and "Flagged" not in post and found(b, "score:0") == [1]
    assert "A cat." in guest.get(f"/b/{b}/wiki/cat") and "No pools yet" in guest.get(f"/b/{b}/pools")
    assert f"cleaned up after {bob.name}" in guest.get("/log")
    r = bob.post(f"/b/{b}/upload", tags="x", rating="safe", files={"picture": ("x.png", picture(), "image/png")})
    assert r.status_code == 403                                       # banned here
    assert ann.get(f"/b/{b}/cleanup?who={ann.name}", status=400)       # not oneself


def test_cleanup_across_the_server(admin, ann, bob, guest):
    b1, b2 = ann.booru(), ann.booru()
    ann.upload(b1, "cat")
    ann.upload(b2, "cat")
    spam_from(bob, b1)
    bob.upload(b2, "spam")
    people = admin.get("/admin/people")
    assert bob.name in people and f'value="{bob.name}@testserver"' in people
    r = admin.post("/admin/people", page="/admin/people", action="cleanup", who=[f"{bob.name}@testserver"])
    assert r.status_code == 200 and "Clean up and suspend them" in r.text and found(b1, "spam") == [3, 2]   # a preview
    admin.post("/admin/people", page="/admin/people", action="cleanup", confirmed="true", who=[f"{bob.name}@testserver"])
    assert found(b1, "spam") == [] and found(b2, "spam") == []
    with SessionLocal() as db:
        assert db.scalar(select(User).where(User.username == bob.name)).suspended
    admin.post("/admin/people", page="/admin/people", action="restore", who=[f"{bob.name}@testserver"])
    with SessionLocal() as db:
        assert not db.scalar(select(User).where(User.username == bob.name)).suspended
    assert admin.get(f"/admin/cleanup?who={admin.name}", status=400)
    assert ann.get(f"/admin/cleanup?who={bob.name}", status=403)


def test_bulk_review_and_flags(ann, bob, guest):
    b = ann.booru(policy="review")
    for t in ("one", "two", "three"):
        bob.upload(b, t)
    page = ann.get(f"/b/{b}/review")
    assert 'name="post" value="1" form="bulk"' in page and "Clean up after them" in page
    ann.post(f"/b/{b}/review", page=f"/b/{b}/review", action="approve", post=["1", "2"])
    assert found(b, "") == [2, 1]
    ann.post(f"/b/{b}/review", page=f"/b/{b}/review", action="remove", post=["3"], reason="Blurry")
    assert "Nothing is waiting" in ann.get(f"/b/{b}/review")
    assert bob.post(f"/b/{b}/review", page=f"/b/{b}/review", action="approve", post=["1"]).status_code == 403
    for n in (1, 2):
        guest_flag = bob.post(f"/b/{b}/{n}/flag", page=f"/b/{b}/{n}/flag", reason="Not wanted here")
        assert guest_flag.status_code == 303
    assert 'form="flagged"' in ann.get(f"/b/{b}/flags") and 'form="flagged"' not in guest.get(f"/b/{b}/flags")
    ann.post(f"/b/{b}/flags", page=f"/b/{b}/flags", action="keep", post=["1"])
    ann.post(f"/b/{b}/flags", page=f"/b/{b}/flags", action="remove", post=["2"])
    assert found(b, "") == [1] and found(b, "status:flagged") == []


def test_word_filters(admin, ann, bob, guest):
    b = ann.booru(policy="anyone")
    ann.upload(b, "cat")
    try:
        admin.post("/admin/settings/filters", page="/admin", blocked_words="pills\nspam.example", held_words="casino*")
        assert "blocked words: 2 added, 0 taken off" in guest.get("/log") and "spam.example" not in guest.get("/log")
        refused = bob.post(f"/b/{b}/1/comment", text="Cheap PILLS here")
        assert refused.status_code == 422 and "isn&#39;t allowed here" in refused.text
        assert bob.post(f"/b/{b}/1/comment", text="go to https://www.spam.example/x").status_code == 422
        assert bob.post(f"/b/{b}/1/comment", text="spills happen").status_code == 303
        bob.upload(b, "pills", status=422)
        assert bob.post("/settings/profile", page="/settings", display_name="Bob", bio="see spam.example").status_code == 422
        bob.post(f"/b/{b}/1/comment", text="Best casinos online")
        assert "Best casinos" not in guest.get(f"/b/{b}/1") and "Best casinos" in ann.get(f"/b/{b}/review")
        bob.upload(b, "casino_royale")
        assert found(b, "casino_royale") == [] and "casino royale" in ann.get(f"/b/{b}/review")
        assert ann.post(f"/b/{b}/1/comment", text="pills are banned here").status_code == 303     # a moderator
        ann.post(f"/b/{b}/switches", page=f"/b/{b}/settings", notice="", blocked_words="frogs, toads")
        assert bob.post(f"/b/{b}/1/comment", text="FROGS!").status_code == 422
        assert "frogs" in ann.get(f"/b/{b}/settings")
    finally:
        admin.post("/admin/settings/filters", page="/admin", action="reset")


def test_invites(admin, ann, guest):
    from fedibooru.config import settings
    try:
        admin.post("/admin/settings/emergency", page="/admin", **{**EMERGENCY_OFF, "open_signups": ""})
        assert not settings.open_signups
        assert "doesn't take new accounts" in guest.get("/register")
        assert ann.post("/invites", page="/settings", uses="1").status_code == 403       # only admins, for now
        admin.post("/invites", page="/invites", uses="2", days="7")
        code = re.search(r"/register\?invite=([\w-]+)", admin.get("/invites")).group(1)
        names = []
        for n in range(3):
            c = TestClient(app, follow_redirects=False)
            page = c.get(f"/register?invite={code}").text
            name = f"invited{next(_n)}"
            r = c.post("/register", data={"csrf": csrf_of(page), "username": name, "password": "correct horse",
                                          "agree": "true", "invite": code})
            if n < 2:
                assert "root_person invited you" in page and r.status_code == 303, r.text[-500:]
                names.append(name)
            else:
                assert r.status_code == 403 and "used up" in r.text
        people = admin.get("/admin/people")
        assert all(n in people for n in names) and people.count(">root_person</a>") >= 2
        assert "2 of 2" in admin.get("/invites")
        admin.post("/admin/settings/joining", page="/admin", captcha="", booru_creation="members", boorus_per_day="5",
                   invites_from_members="true")
        ann.post("/invites", page="/invites", uses="50", days="0")
        mine = ann.get("/invites")
        assert "0 of 1" in mine and "no end" not in mine                              # one person, and it ends
        invite_id = re.search(r'name="revoke" value="(\d+)"', mine).group(1)
        ann.post("/invites", page="/invites", revoke=invite_id)
        assert "taken back" in ann.get("/invites")
    finally:
        admin.post("/admin/settings/emergency", page="/admin", action="reset")
        admin.post("/admin/settings/joining", page="/admin", action="reset")


def test_limited_and_blocked_servers(admin, ann, guest):
    from fedibooru import boorus
    from fedibooru.models import BlockedServer
    b = ann.booru()
    admin.post("/admin/server", page="/admin", domain="spam.example", action="limit")
    assert "limited" in admin.get("/admin/servers") and "limited the server spam.example" in guest.get("/log")
    with SessionLocal() as db:
        someone = User(username="far", domain="sub.spam.example", local=False, ap_id="https://sub.spam.example/u/far")
        db.add(someone)
        db.commit()
        booru = db.scalar(select(Booru).where(Booru.name == b))
        assert boorus.held_back(db, someone, booru)
        from fedibooru.ap.remote import is_blocked
        assert not is_blocked(db, "https://spam.example/inbox")
    admin.post("/admin/server", page="/admin", domain="spam.example", action="block")
    with SessionLocal() as db:
        assert db.get(BlockedServer, "spam.example").level == "block" and is_blocked(db, "https://spam.example/inbox")
    admin.post("/admin/server", page="/admin", domain="spam.example", action="unblock")
    with SessionLocal() as db:
        assert db.get(BlockedServer, "spam.example") is None and not boorus.held_back(db, db.scalar(select(User).where(User.username == "far")), booru)


def test_timed_bans_and_suspensions(admin, ann, bob):
    from datetime import timedelta
    from fedibooru.models import Role, utcnow
    b = ann.booru()
    ann.post(f"/b/{b}/role", page=f"/b/{b}/settings", who=bob.name, role="banned", days="1")
    assert "until" in ann.get(f"/b/{b}/settings")
    assert "banned from this booru until" in bob.upload(b, "x", status=403)
    with SessionLocal() as db:
        db.scalar(select(Role).where(Role.role == "banned", Role.user_id == db.scalar(select(User.id).where(User.username == bob.name)))).until = utcnow() - timedelta(seconds=1)
        db.commit()
    bob.upload(b, "x")
    assert bob.name not in ann.get(f"/b/{b}/settings").split('id="people"')[1].split("</ul>")[0]
    admin.post("/admin/person", page="/admin", who=bob.name, action="suspend", days="7")
    assert bob.c.get("/settings").status_code == 303                                  # logged out while suspended
    assert "suspended " + bob.name + " for 7 days" in admin.get("/log")
    assert "suspended until" in bob.post("/login", page="/login", username=bob.name, password="correct horse").text
    with SessionLocal() as db:
        db.scalar(select(User).where(User.username == bob.name)).suspended_until = utcnow() - timedelta(seconds=1)
        db.commit()
    assert bob.post("/login", page="/login", username=bob.name, password="correct horse").status_code == 303   # over by itself
    assert bob.c.get("/settings").status_code == 200


def test_admin_tabs(admin, ann):
    from fedibooru import sitesettings
    from fedibooru.web.deps import templates
    seen = ""
    for key, path, title in templates.env.globals["ADMIN_TABS"]:
        page = admin.get(path)
        assert page.count(f'<a href="{path}" aria-current="page">{title}</a>') == 1, path
        ann.get(path, 403)
        seen += page
    for section in sitesettings.SECTIONS:                                              # each on one tab, where saving leads back to
        assert seen.count(f'action="/admin/settings/{section}"') == 1, section
        lead = admin.post(f"/admin/settings/{section}", page="/admin", action="reset").headers["location"]
        assert lead.endswith(f"#{section}") and f'<h2 id="{section}">' in admin.get(lead), section
    assert all(f'<h2 id="{x}">' in seen for x in ("rating", "forbidden", "servers"))


def test_the_list_of_users(admin, ann, bob):
    from fedibooru import people
    b = ann.booru()
    for tag in ("a", "b", "c"):
        ann.upload(b, tag)
    first = bob.upload(b, "d").split("?")[0]
    bob.upload(b, "e")
    bob.post(f"{first}/comment", page=first, text="Hello")
    ann.post(f"{first}/remove", page=first, reason="Off topic")
    with SessionLocal() as db:
        rows = {r.user.username: r for r in people.listed(db, q=ann.name)[0] + people.listed(db, q=bob.name)[0]}
        a, o = rows[ann.name], rows[bob.name]
        assert (a.posts, a.removed, a.comments, a.moderates) == (3, 0, 0, 1) and a.space > 0 and a.active
        assert (o.posts, o.removed, o.moderates) == (1, 1, 0)
        for sort in people.SORTS:
            for show in people.SHOWS:
                people.listed(db, True, "", show, sort)
        everyone, page = [], 1
        while (found := people.listed(db, page=page))[0]:
            everyone += [r.user.id for r in found[0]]
            page += 1
        assert len(everyone) == len(set(everyone)) == found[1]
        by_posts = [r.posts for r in people.listed(db, sort="posts")[0]]
        assert by_posts == sorted(by_posts, reverse=True)
        assert people.listed(db, q="100%_")[1] == 0                                    # not wildcards
    page = admin.get(f"/admin/people?q={bob.name}")
    assert bob.name in page and f">{ann.name}</a>" not in page
    # Acting on someone leads back to the same list.
    where = f"/admin/people?q={bob.name}&sort=name"
    r = admin.post("/admin/person", page=where, who=f"{bob.name}@testserver", action="suspend", days="1", back=where)
    assert r.headers["location"] == where and "Lift the suspension" in admin.get(where)
    assert bob.name in admin.get(f"/admin/people?show=suspended&q={bob.name}")
    assert bob.name not in admin.get("/admin/people?show=admins")
    assert admin.post("/admin/person", page=where, who=bob.name, action="restore", back="//evil.test").headers["location"] == "/"
    assert ">Made here</a>" in admin.get("/admin/people?where=elsewhere") and ">From other servers</a>" in admin.get("/admin/people")
    admin.get("/admin/people?page=9999&sort=nonsense&show=nonsense")


def test_an_admin_resets_a_password(admin, ann, bob):
    where = f"/admin/password?who={bob.name}"
    assert where in admin.get(f"/u/{bob.name}") and where in admin.get("/admin/people")
    assert where not in ann.get(f"/u/{bob.name}")
    assert admin.post("/admin/person", who=bob.name, action="password").headers["location"] == where
    assert "Reset the password" in admin.get(where) and bob.c.get("/settings").status_code == 200       # nothing yet
    r = admin.post("/admin/password", page=where, who=bob.name)
    new = html.unescape(re.search(r"<code data-copy[^>]*>([^<]+)</code>", r.text)[1])
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert new not in admin.get(where)
    log = admin.get("/log")
    assert f"reset the password of {bob.name}" in log and new not in log
    assert bob.c.get("/settings").status_code == 303                                  # logged out
    assert bob.post("/login", page="/login", username=bob.name, password="correct horse").status_code == 400
    assert bob.post("/login", page="/login", username=bob.name, password=new).status_code == 303
    # Not for others, and not to take over an admin.
    assert ann.post("/admin/password", who=bob.name).status_code == 403
    assert admin.post("/admin/password", who=admin.name).status_code == 400
    assert admin.post("/admin/password", who="nobody_at_all").status_code == 404
    assert admin.c.post("/admin/password", data={"who": bob.name}).status_code == 403          # without the form's token
    with SessionLocal() as db:
        db.scalar(select(User).where(User.username == ann.name)).is_admin = True
        db.commit()
    assert admin.post("/admin/password", who=ann.name).status_code == 403
    assert ann.c.get("/settings").status_code == 200


def test_banned_files(admin, ann, bob):
    b = ann.booru()
    data = picture()
    assert bob.get(f"/b/{b}/banned-files", status=403)
    ann.post(f"/b/{b}/banned-files", page=f"/b/{b}/banned-files", files={"picture": ("x.png", data, "image/png")}, reason="Spam picture")
    page = ann.get(f"/b/{b}/banned-files")
    assert "Spam picture" in page and hashlib.sha256(data).hexdigest()[:16] in page
    assert "can&#39;t be posted again" in bob.upload(b, "x", data=data, status=403)
    other = ann.booru()
    bob.upload(other, "x", data=data)                                                # only that booru
    ban_id = re.search(r'name="lift" value="(\d+)"', page).group(1)
    ann.post(f"/b/{b}/banned-files", page=f"/b/{b}/banned-files", lift=ban_id)
    bob.upload(b, "x", data=data)
    assert ann.post(f"/b/{b}/banned-files", page=f"/b/{b}/banned-files", sha256="nothex").status_code == 400
    admin.post("/admin/banned-files", page="/admin/banned-files", sha256=hashlib.sha256(data).hexdigest())
    assert "everywhere" in admin.get("/admin/banned-files")
    bob.upload(ann.booru(), "x", data=data, status=403)


def join_from(address, invite=""):
    """Make an account from a network address. Returns its name and the response."""
    c = TestClient(app, follow_redirects=False, client=(address, 40000))
    page = c.get("/register" + (f"?invite={invite}" if invite else "")).text
    name = f"net{next(_n)}"
    r = c.post("/register", data={"csrf": csrf_of(page), "username": name, "password": "correct horse", "agree": "true",
                                  **({"invite": invite} if invite else {})})
    return name, r


def test_addresses(admin, guest):
    from datetime import timedelta
    from fedibooru.models import BlockedNetwork, utcnow
    assert "network address you made your account from" in guest.get("/about") and "for 30 days" in guest.get("/register")
    one, r = join_from("203.0.113.7")
    assert r.status_code == 303
    two, _ = join_from("203.0.113.99")                     # the same /24
    three, _ = join_from("2001:db8:1:2::5")
    four, _ = join_from("198.51.100.1")
    with SessionLocal() as db:
        u = db.scalar(select(User).where(User.username == one))
        assert u.signup_address == "203.0.113.7" and u.last_address == "203.0.113.7"
    people = admin.get("/admin/people")
    assert "203.0.113…" in people and "+1" in people and "2001:db8:1:2…" in people
    assert "203.0.113.7" not in guest.get("/log") and "203.0.113" not in guest.get(f"/u/{one}")
    assert admin.get(f"/admin/cleanup?who={one}").count(two) >= 1                  # "other accounts from the same network"
    same = admin.get("/admin/people?network=203.0.113.50")
    assert one in same and two in same and four not in same and "Accounts from 203.0.113.0/24" in same

    admin.post("/admin/people", page="/admin/people", action="block_networks", who=[f"{one}@testserver"])
    try:
        assert "203.0.113.0/24" in admin.get("/admin/networks") and "stopped sign-ups from a network" in guest.get("/log")
        assert "203.0.113" not in guest.get("/log")
        _, r = join_from("203.0.113.200")
        assert r.status_code == 403 and "from your network" in r.text
        assert join_from("198.51.100.2")[1].status_code == 303                       # another network
        admin.post("/invites", page="/invites", uses="1", days="1")
        code = re.search(r"/register\?invite=([\w-]+)", admin.get("/invites")).group(1)
        assert join_from("203.0.113.201", code)[1].status_code == 303                # an invite still works
        admin.post("/admin/networks", page="/admin/networks", network="2001:db8:1:2::77", action="block", days="1")
        assert join_from("2001:db8:1:2::abc")[1].status_code == 403
        with SessionLocal() as db:
            db.get(BlockedNetwork, "2001:db8:1:2::/64").until = utcnow() - timedelta(seconds=1)
            db.commit()
        assert join_from("2001:db8:1:2::abd")[1].status_code == 303                  # over by itself
        assert admin.post("/admin/networks", page="/admin/networks", network="10.0.0.0/4", action="block").status_code == 400
    finally:
        for net in ("203.0.113.0/24", "2001:db8:1:2::/64"):
            admin.post("/admin/networks", page="/admin/networks", network=net, action="unblock")

    # Forgetting: old ones after the set time, all of them when it's 0, and someone's own when they delete their account.
    with SessionLocal() as db:
        u = db.scalar(select(User).where(User.username == two))
        u.created_at = u.address_seen_at = utcnow() - timedelta(days=31)
        db.commit()
    admin.get("/admin/people")
    with SessionLocal() as db:
        u = db.scalar(select(User).where(User.username == two))
        assert u.signup_address is None and u.last_address is None
    try:
        admin.post("/admin/settings/addresses", page="/admin", keep_addresses_days="0")
        with SessionLocal() as db:
            assert not db.scalar(select(User).where(User.signup_address.is_not(None)))
        assert "doesn&#39;t keep the network address" in guest.get("/about") or "doesn't keep the network address" in guest.get("/about")
        five, _ = join_from("192.0.2.9")
        with SessionLocal() as db:
            assert db.scalar(select(User).where(User.username == five)).signup_address is None
    finally:
        admin.post("/admin/settings/addresses", page="/admin", action="reset")


def test_quality_rules(ann, bob):
    b = ann.booru()
    ann.post(f"/b/{b}/moderation", page=f"/b/{b}/settings", min_width="100", min_height="0", min_tags="2", need_source="true",
             flags_to_hide="0", blocked_servers="")
    assert "at least 100 × 1 pixels, at least 2 tags, a source for each" in " ".join(bob.get(f"/b/{b}/upload").split())
    assert "at least 100 pixels wide" in bob.upload(b, "cat dog", source="https://example.com/x", status=422)
    big = picture(size=(120, 50))
    assert "at least 2 tags" in bob.upload(b, "cat tagme", data=big, source="https://example.com/x", status=422)
    assert "needs a source" in bob.upload(b, "cat dog", data=big, status=422)
    bob.upload(b, "cat dog", data=big, source="https://example.com/x")
    ann.upload(b, "cat")                                                  # moderators aren't held to them
    assert found(b, "") == [2, 1] and "narrowest upload: 0 → 100" in ann.get("/log")


def test_flags_hide_posts(admin, ann, bob, guest):
    b = ann.booru()
    ann.upload(b, "cat")
    ann.post(f"/b/{b}/moderation", page=f"/b/{b}/settings", min_width="0", min_height="0", min_tags="0", flags_to_hide="2",
             blocked_servers="")
    carl = Person()
    bob.post(f"/b/{b}/1/flag", page=f"/b/{b}/1/flag", reason="This is spam")
    assert found(b, "") == [1]
    try:
        settings.new_account_hours = 24                                  # carl is new: his flag doesn't count
        carl.post(f"/b/{b}/1/flag", page=f"/b/{b}/1/flag", reason="Spam as well")
        assert found(b, "") == [1]
    finally:
        settings.new_account_hours = 0
    Person().post(f"/b/{b}/1/flag", page=f"/b/{b}/1/flag", reason="Spam again")
    assert found(b, "") == [] and "hidden while this booru" in guest.get(f"/b/{b}/1", status=403)
    assert "Hidden from everyone but moderators" in ann.get(f"/b/{b}/1") and f'href="/b/{b}/1"><img' not in guest.get(f"/b/{b}/flags")
    assert "/b/" + b + "/1" in ann.get(f"/b/{b}/posts?q=status:hidden") and found(b, "status:hidden") == []
    assert "hid post 1 after 2 flags" in guest.get("/log")
    ann.post(f"/b/{b}/1/flags", page=f"/b/{b}/1", action="keep")
    assert found(b, "") == [1] and guest.get(f"/b/{b}/1")


def test_moderator_notes(admin, ann, bob):
    b = ann.booru()
    bob.upload(b, "cat")
    assert bob.get(f"/b/{b}/notes?who={bob.name}", status=403)
    ann.post(f"/b/{b}/notes?who={bob.name}", page=f"/b/{b}/notes?who={bob.name}", text="Warned about reposting")
    page = ann.get(f"/b/{b}/notes?who={bob.name}")
    assert "Warned about reposting" in page and ann.name in page
    assert "Notes about them" in ann.get(f"/b/{b}/cleanup?who={bob.name}")
    ann.post(f"/b/{b}/role", page=f"/b/{b}/settings", who=bob.name, role="approved")
    assert "Notes (1)" in ann.get(f"/b/{b}/settings")
    other = ann.booru()
    assert "Warned" not in ann.get(f"/b/{other}/notes?who={bob.name}")             # each booru has its own
    assert "Warned" not in admin.get(f"/admin/notes?who={bob.name}")               # and the admins theirs
    admin.post(f"/admin/notes?who={bob.name}", page=f"/admin/notes?who={bob.name}", text="Same person as spam_a")
    assert "Notes (1)" in admin.get("/admin/people") and "Same person" not in bob.get(f"/u/{bob.name}")
    assert ann.get(f"/admin/notes?who={bob.name}", status=403)
    note = re.search(r'name="drop" value="(\d+)"', page).group(1)
    ann.post(f"/b/{b}/notes?who={bob.name}", page=f"/b/{b}/notes?who={bob.name}", drop=note)
    assert "No notes yet" in ann.get(f"/b/{b}/notes?who={bob.name}")


def test_booru_blocks_servers(ann, guest):
    from fedibooru import boorus
    b = ann.booru()
    r = ann.post(f"/b/{b}/moderation", page=f"/b/{b}/settings", min_width="0", min_height="0", min_tags="0", flags_to_hide="0",
                 blocked_servers="https://spam.example/\n@someone@other.example\nnot a server")
    assert r.status_code == 400 and "isn&#39;t another server" in r.text
    ann.post(f"/b/{b}/moderation", page=f"/b/{b}/settings", min_width="0", min_height="0", min_tags="0", flags_to_hide="0",
             blocked_servers="https://spam.example/\n@someone@other.example")
    assert "blocked spam.example" in guest.get("/log")
    with SessionLocal() as db:
        booru = db.scalar(select(Booru).where(Booru.name == b))
        assert booru.blocked_servers == "spam.example\nother.example"
        far = User(username="far2", domain="sub.spam.example", local=False, ap_id="https://sub.spam.example/u/far2")
        near = User(username="near", domain="fine.example", local=False, ap_id="https://fine.example/u/near")
        db.add_all([far, near])
        db.commit()
        with pytest.raises(ServiceError, match="people from your server"):
            boorus.may_take_part(db, far, booru)
        boorus.may_take_part(db, near, booru)


def test_profile_page(ann, bob, guest):
    b = ann.booru()
    ann.upload(b, "cat")
    ann.upload(b, "dog")
    r = ann.post("/settings/page/pictures", page="/settings/page", files={"avatar": ("a.png", picture(), "image/png"),
                                                                          "banner": ("b.png", picture(size=(900, 300)), "image/png")})
    assert r.status_code == 303
    ann.post("/settings/page/links", page="/settings/page", label=["Art", "Pronouns", "", ""], value=["https://example.com/ann", "she/her", "", ""])
    assert ann.post("/settings/page/links", page="/settings/page", label=["Only a label"], value=[""]).status_code == 400
    assert ann.post("/settings/page/css", page="/settings/page", css="body { background: url(https://x.example/a.png) }").status_code == 400
    ann.post("/settings/page/css", page="/settings/page", css=".profile h1 { color: red }")
    ann.post("/settings/page/look", page="/settings/page", page_accent="pink")
    ann.post(f"/b/{b}/2/showcase", page=f"/b/{b}/2")
    page = guest.get(f"/u/{ann.name}")
    assert 'class="profile-banner"' in page and 'class="avatar big"' in page and 'rel="me nofollow noopener"' in page and "she/her" in page
    assert 'data-accent="pink"' in page and f"/u/{ann.name}/style.css" in page and "Shown first" in page
    assert "Favourites" not in page                                                   # show_favourites was left unticked
    assert "color: red" in guest.get(f"/u/{ann.name}/style.css")
    for src in re.findall(r'<img class="(?:profile-banner|avatar big)" src="([^"]+)"', page) or ["missing"]:
        assert guest.c.get(src).headers["content-type"] == "image/webp", src
    assert "On your page" in ann.get(f"/b/{b}/2") and "Take off" in ann.get("/settings/page")
    actor = guest.c.get(f"/u/{ann.name}", headers={"Accept": "application/activity+json"}).json()
    assert actor["icon"]["url"].startswith("http") and actor["image"] and actor["attachment"][1] == {"type": "PropertyValue", "name": "Pronouns", "value": "she/her"}
    bob.post("/theme", page="/settings", theme="", own_look="true")
    assert f"/u/{ann.name}/style.css" not in bob.get(f"/u/{ann.name}")            # bob sees everything his own way


def test_messages_here(admin, ann, bob, guest):
    assert guest.c.get("/messages").status_code in (303, 401)
    ann.post(f"/messages/{bob.name}", page="/messages", text="Hello bob")
    assert "✉ 1" in bob.get("/help") and "Messages (1)" in bob.get("/help")
    thread = bob.get(f"/messages/{ann.name}")
    assert "Hello bob" in thread and "✉" not in bob.get("/help")                 # read now
    bob.post(f"/messages/{ann.name}", page=f"/messages/{ann.name}", text="Hi ann")
    assert "Hi ann" in ann.get(f"/messages/{bob.name}") and "seen" in ann.get(f"/messages/{bob.name}")
    assert bob.name in ann.get("/messages")

    # Who may write, and blocking.
    carl = Person()
    bob.post("/messages/settings", page="/messages", messages_from="nobody")
    assert carl.post(f"/messages/{bob.name}", page="/messages", text="hey").status_code == 403
    assert ann.post(f"/messages/{bob.name}", page="/messages", text="still me").status_code == 303   # ann wrote to him... and he answered
    bob.post("/messages/settings", page="/messages", messages_from="everyone")
    carl.post(f"/messages/{bob.name}", page="/messages", text="hey")
    bob.post(f"/messages/{carl.name}/block", page=f"/messages/{carl.name}", action="block")
    assert carl.post(f"/messages/{bob.name}", page="/messages", text="again").status_code == 403
    assert "again" not in bob.get(f"/messages/{carl.name}") and carl.name in bob.get("/messages")
    bob.post(f"/messages/{carl.name}/block", page="/messages", action="unblock")

    # Reporting shows it to the admins, and no other message.
    with SessionLocal() as db:
        from fedibooru.models import Message
        hey = db.scalar(select(Message).where(Message.text == "hey")).id
        hello = db.scalar(select(Message).where(Message.text == "Hello bob")).id
    bob.post(f"/messages/m/{hey}", page=f"/messages/{carl.name}", action="report", reason="Spam")
    reported = admin.get("/admin/messages")
    assert "hey" in reported and "Spam" in reported and "Hello bob" not in reported
    assert ann.get("/admin/messages", status=403)
    assert carl.post(f"/messages/m/{hello}", page="/messages", action="hide").status_code == 404      # not his

    # Taking back, and removing from one's own list.
    ann.post(f"/messages/m/{hello}", page="/messages", action="unsend")
    assert "Hello bob" not in bob.get(f"/messages/{ann.name}")
    with SessionLocal() as db:
        hi = db.scalar(select(Message).where(Message.text == "Hi ann")).id
    ann.post(f"/messages/m/{hi}", page="/messages", action="hide")
    assert "Hi ann" not in ann.get(f"/messages/{bob.name}") and "Hi ann" in bob.get(f"/messages/{ann.name}")
    assert ann.post(f"/messages/{ann.name}", page="/messages", text="me").status_code == 400
    assert ann.post(f"/messages/{bob.name}", page="/messages", text="   ").status_code == 400


def test_artist_pages(admin, ann, bob, guest):
    one, two = ann.booru(), bob.booru()
    ann.upload(one, "artist:mei_tan cat")
    bob.upload(two, "artist:meitan dog")
    page = guest.get("/artist/mei_tan")
    assert "Nobody has started a page" in page and one.title() in page and two.title() not in page
    assert guest.c.get("/artist/nobody_at_all").status_code == 404
    assert f"/artist/mei_tan" in guest.get(f"/b/{one}/1")                    # the tag list links to it
    assert ann.post("/artist/mei_tan", page="/artist/mei_tan", new_name="mei_tan", other_names="meitan",
                    about="Draws cats.", label=["Site"], value=["javascript:alert(1)"]).status_code == 400
    ann.post("/artist/mei_tan", page="/artist/mei_tan", new_name="mei_tan", other_names="meitan  めい",
             about="Draws cats.", label=["Site", ""], value=["https://example.com/mei", ""], account="@mei@example.social")
    page = guest.get("/artist/meitan")                                         # another name leads to the page
    assert "Draws cats." in page and one.title() in page and two.title() in page and "@mei@example.social" in page
    assert "めい" in page and "example.com/mei" in page
    assert sorted(found(None, "artist:meitan")) == [1, 1] and sorted(found(None, "mei_tan")) == [1, 1]
    assert found(two, "めい") == [1]                                            # any name finds their work anywhere
    assert "mei_tan" in guest.get("/artists?q=mei") and "mei_tan" in guest.get("/artists?start=m")
    assert bob.post("/artist/other_one", page="/artists", new_name="other_one", other_names="meitan").status_code == 409

    # Every version is kept, and one can go back.
    bob.post("/artist/mei_tan", page="/artist/mei_tan", new_name="mei_tan", other_names="meitan めい", about="Spam!",
             label=["Site"], value=["https://example.com/mei"], account="mei@example.social")
    assert "Spam!" in guest.get("/artist/mei_tan")
    with SessionLocal() as db:
        from fedibooru.models import Artist, ArtistVersion
        artist_id = db.scalar(select(Artist.id).where(Artist.name == "mei_tan"))
        first = db.scalar(select(ArtistVersion.id).where(ArtistVersion.artist_id == artist_id).order_by(ArtistVersion.id))
    assert "Go back to this" in ann.get("/artist/mei_tan/history")
    ann.post("/artist/mei_tan/revert", page="/artist/mei_tan/history", version=str(first))
    assert "Draws cats." in guest.get("/artist/mei_tan") and "Spam!" not in guest.get("/artist/mei_tan")

    # Locking.
    admin.post("/artist/mei_tan/manage", page="/artist/mei_tan", action="lock")
    assert bob.post("/artist/mei_tan", page="/artist/mei_tan", new_name="mei_tan", about="x").status_code == 403
    assert bob.post("/artist/mei_tan/manage", page="/artist/mei_tan", action="unlock").status_code == 403

    # Claiming it.
    bob.post("/artist/mei_tan/manage", page="/artist/mei_tan", action="claim", reason="My site links here.")
    assert "told the admins" in bob.get("/artist/mei_tan")
    claims = admin.get("/admin/artists")
    assert "My site links here." in claims and bob.name in claims
    with SessionLocal() as db:
        from fedibooru.models import ArtistClaim
        claim_id = db.scalar(select(ArtistClaim.id).where(ArtistClaim.artist_id == artist_id))
    assert ann.post(f"/admin/artists/{claim_id}", page="/artist/mei_tan", action="approve").status_code == 403
    admin.post(f"/admin/artists/{claim_id}", page="/admin/artists", action="approve")
    post = guest.get(f"/b/{one}/1")
    assert "<dt>Artist</dt>" in post and "Uploaded by" in post and "mei_tan" in guest.get(f"/u/{bob.name}")
    bob.post("/artist/mei_tan", page="/artist/mei_tan", new_name="mei_tan", other_names="meitan めい", about="It's me, Mei.",
             label=["Site"], value=["https://example.com/mei"], account="mei@example.social")
    assert "It&#x27;s me, Mei." in guest.get("/artist/mei_tan")                # the artist can edit while it's locked

    # Do not post.
    assert bob.post("/artist/mei_tan/manage", page="/artist/mei_tan", action="dnp").status_code == 403
    admin.post("/artist/mei_tan/manage", page="/artist/mei_tan", action="dnp", reason="Asked on 2026-12-01.")
    assert "Do not post." in guest.get("/artist/mei_tan") and "do not post" in guest.get("/artists?q=mei")
    assert "asked that their work not be posted" in ann.upload(one, "artist:mei_tan bird", status=403)
    assert "asked" in bob.upload(two, "artist:meitan bird", status=403)          # under another name, in another booru
    ann.upload(one, "mei_tan bird", status=403)                                  # the tag is an artist's here already
    ann.upload(one, "bird")
    assert ann.edit(f"/b/{one}/2", "bird artist:めい", "bird").status_code == 403
    bob.post("/artist/mei_tan/manage", page="/artist/mei_tan", action="allow")   # the artist can lift it
    ann.upload(one, "artist:mei_tan bird")

    # A booru whose tag of that name is someone else.
    admin.post("/artist/mei_tan/manage", page="/artist/mei_tan", action="unlink", booru=two)
    page = guest.get("/artist/mei_tan")
    assert "Someone else of the same name" in page and sorted(found(None, "artist:mei_tan")) == [1, 3]   # only one's
    assert found(two, "mei_tan") == []
    assert "<dt>Artist</dt>" not in guest.get(f"/b/{two}/1")
    admin.post("/artist/mei_tan/manage", page="/artist/mei_tan", action="link", booru=two)
    assert found(two, "mei_tan") == [1]


def test_what_visitors_see(ann, guest):
    b = ann.booru()
    ann.upload(b, "cat")
    ann.upload(b, "cat")
    page = guest.get(f"/b/{b}/1")
    assert "Add to favourites" not in page and "Show on my page" not in page and "Vote up" not in page
    assert "to keep favourites, vote and comment" in page and "Report it privately" in page and "Suggest removing it" in page
    assert 'rel="prev"' in page and "‹ Newer" in page and "data-zoom" in page
    mine = ann.get(f"/b/{b}/1")
    assert "Add to favourites" in mine and "Vote up" in mine and "to keep favourites" not in mine
    assert 'class="phone-only quick button"' in mine and 'class="phone-only quick"' in page     # Upload, or Log in
    front = guest.get("/")
    assert "A networked picture board server" in front and "/about#how" in front and 'class="theme-look"' in front
    assert front.index("Boorus here") < front.index("Newest pictures") and ann.get("/").index("Boorus here") < ann.get("/").index("Newest from following")
    assert 'id="how"' in guest.get("/about") and 'href="/settings#look">Look' in ann.get("/")
    assert 'class="cards"' in guest.get("/help")


def test_tags_page_by_kind(ann, guest):
    b = ann.booru()
    ann.upload(b, "artist:mei character:giko cat meta:highres")
    def listed(path):
        return guest.get(path).split("Aliases and implications</a></form>")[1]
    page = listed(f"/b/{b}/tags")
    assert page.index(">Artists") < page.index(">Characters") < page.index(">General") < page.index(">Meta") and ">Series" not in page
    assert "<code>-</code>" in guest.get(f"/b/{b}/tags") and "<code>~</code>" in guest.get(f"/b/{b}/tags")
    only = listed(f"/b/{b}/tags?kind=artist")
    assert "mei" in only and "cat" not in only and "All kinds" in only and "Artist tags" in guest.get(f"/b/{b}/tags?kind=artist")
    assert "giko" in listed(f"/b/{b}/tags?q=gik") and "cat" not in listed(f"/b/{b}/tags?q=gik")


def test_upload_helpers(ann, bob, guest):
    b = ann.booru(policy="review")
    ann.upload(b, "artist:mei_tan cat")
    ann.post(f"/b/{b}/aliases", page=f"/b/{b}/aliases", action="alias", first="kitty", second="cat")
    got = guest.c.get(f"/api/kinds?booru={b}&names=mei_tan cat kitty nothing_here").json()
    assert got["mei_tan"]["type"] == "artist" and got["cat"]["count"] == 1 and "nothing_here" not in got
    assert got["kitty"] == {"alias": "cat"}
    live, _ = load(f"/b/{b}/1")
    assert guest.c.get(f"/api/seen?booru={b}&sha256={live.sha256}").json() == {}         # only for people who can upload
    assert bob.c.get(f"/api/seen?booru={b}&sha256={live.sha256}").json() == {"number": 1, "path": f"/b/{b}/1"}
    assert bob.c.get(f"/api/seen?booru={b}&sha256={'0' * 64}").json() == {}
    held, _ = load(bob.upload(b, "dog"))
    assert held.status == "held"
    assert bob.c.get(f"/api/seen?booru={b}&sha256={held.sha256}").json() == {"held": True}
    assert ann.c.get(f"/api/seen?booru={b}&sha256={held.sha256}").json() == {"held": True}       # a moderator
    other = Person()
    assert other.c.get(f"/api/seen?booru={b}&sha256={held.sha256}").json() == {}
    assert "data-local" in ann.get(f"/b/{b}/upload")


def test_needs_you(admin, ann, bob):
    b = ann.booru(policy="review")
    quiet = ann.booru()
    assert "Nothing needs you right now." in ann.get("/reports")
    bob.upload(b, "cat")
    bob.upload(b, "dog")
    page = ann.get("/reports")
    assert "<h1>Needs you</h1>" in page and "2 pictures wait for approval" in page and f'href="/b/{b}/review"' in page
    assert page.count('class="needs-strip"') == 1 and "Nothing waits in" in page and quiet.title() in page.split("Nothing waits in")[1]
    assert 'Needs you <span class="count">2</span>' in ann.get("/")
    assert "Nothing needs you" in bob.get("/reports")


def test_confirm_and_undo(ann, bob):
    b = ann.booru()
    path = ann.upload(b, "cat")
    bob.post(f"{path}/favourite", page=path, action="add")
    page = bob.get(path)
    assert "Added to your favourites." in page and f'action="{path}/favourite" class="flash done"' in page and ">Undo</button>" in page
    assert 'name="action" value="remove"' in page.split('class="flash done"')[1].split("</form>")[0]
    bob.post(f"{path}/favourite", page=path, action="remove")                         # what Undo sends
    page = bob.get(path)
    assert "Taken out of your favourites." in page and "In your favourites" not in page and "Added to your" not in page
    assert "Taken out of" not in bob.get(path)                                         # shown once
    bob.post(f"/b/{b}/follow", page=f"/b/{b}/posts", action="follow")
    assert f"You follow {b.title()} now." in bob.get(f"/b/{b}/posts")
    bob.post(f"{path}/showcase", page=path)
    page = bob.get(path)
    assert "on your page now." in page and f'action="{path}/showcase" class="flash done"' in page


def test_uploader_is_told_why(ann, bob):
    b = ann.booru(policy="review")
    first = bob.upload(b, "cat")
    second = bob.upload(b, "dog")
    page = ann.get(f"/b/{b}/review")
    assert 'value="Wrong rating" data-key="2"' in page and "data-card" in page and 'name="other"' in page
    ann.post(f"{first}/remove", page=f"/b/{b}/review", reason="Wrong rating", other="", back=f"/b/{b}/review")
    assert "Turned down post 1. Whoever sent it is told why." in ann.get(f"/b/{b}/review")
    ann.post(f"{second}/remove", page=f"/b/{b}/review", other="Already on the other booru", back=f"/b/{b}/review")
    assert '<span class="count" title="Unread messages">✉ 2</span>' in bob.get("/")
    inbox = bob.get("/messages")
    assert "didn't take your post 1." in inbox and "Why: Wrong rating" in inbox and "Why: Already on the other booru" in inbox
    assert "✉" not in bob.get("/")                                          # seen now
    live = bob.upload(ann.booru(), "bird")
    ann.post(f"{live}/remove", reason="")                                     # a moderator elsewhere, no reason given
    inbox = bob.get("/messages")
    assert "removed your post 1." in inbox
    mine = bob.upload(ann.booru(), "fish")
    bob.post(f"{mine}/remove")                                                # their own: nobody to tell
    assert bob.get("/messages").count("your post") == 3
    assert "From moderators" not in ann.get("/messages")


def test_booru_reasons(ann, bob):
    b = ann.booru(policy="review")
    page = ann.get(f"/b/{b}/settings")
    assert "Needs better tags\nWrong rating" in page
    fields = dict(min_width=0, min_height=0, min_tags=0, flags_to_hide=0, blocked_servers="")
    ann.post(f"/b/{b}/moderation", page=f"/b/{b}/settings", turn_down_reasons="Not a cat\n\nNot a cat\nToo dark", **fields)
    with SessionLocal() as db:
        assert db.scalar(select(Booru.turn_down_reasons).where(Booru.name == b)) == "Not a cat\nToo dark"
    bob.upload(b, "dog")
    page = ann.get(f"/b/{b}/review")
    assert 'value="Too dark" data-key="2"' in page and "Wrong rating" not in page and "<kbd>2</kbd> turn it down" in page
    ann.post(f"/b/{b}/moderation", page=f"/b/{b}/settings", turn_down_reasons="", **fields)
    assert "Wrong rating" in ann.get(f"/b/{b}/review")


def test_needs_you_only_for_moderators(ann):
    plain = Person()
    assert 'href="/reports"' not in plain.get("/") and 'href="/reports"' not in plain.get("/help")
    ann.booru()
    assert 'href="/reports">Needs you' in ann.get("/")


def _pattern(seed, size=(640, 480), kind="PNG"):
    """A picture of its own, and the same picture at another size or saved another way."""
    import random
    from PIL import ImageDraw
    rnd = random.Random(seed)
    img = Image.new("RGB", (640, 480), (rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)))
    draw = ImageDraw.Draw(img)
    for _ in range(12):
        x, y, r = rnd.randrange(640), rnd.randrange(480), rnd.randrange(30, 160)
        draw.ellipse([x - r, y - r, x + r, y + r], fill=(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)))
    img = img.resize(size)
    out = io.BytesIO()
    img.save(out, kind, **({"quality": 70} if kind == "JPEG" else {}))
    return out.getvalue()


def test_look_alikes(admin, ann, bob):
    from fedibooru import alike
    from fedibooru.models import Favourite, LookAlike
    b = ann.booru()
    first = ann.upload(b, "cat", data=_pattern(1))
    r = bob.post(f"/b/{b}/upload", tags="cat smile", rating="safe", files={"picture": ("x.png", _pattern(1, (320, 240)), "image/png")})
    copy = r.headers["location"]
    assert "It looks just like post 1" in bob.get(copy)
    other = ann.upload(b, "dog", data=_pattern(2))
    page = ann.get(f"/b/{b}/alike")
    assert page.count('class="alike-group"') == 1 and "the same picture" in page and 'value="1" checked' in page   # the bigger one
    assert bob.c.get(f"/b/{b}/alike").status_code == 403
    assert "Look-alikes (1)" in bob.get(first) and "Look-alikes" not in bob.get(other)
    assert f'href="{copy}"' in bob.get(f"{first}/alike")
    assert "1 pair of pictures looks very alike" in ann.get("/reports")
    ann.post(f"{first}/favourite", page=first, action="add")
    bob.post(f"{copy}/favourite", page=copy, action="add")
    ann.post(f"/b/{b}/alike", page=f"/b/{b}/alike", action="remove", keep=1, post=[2], group=[1, 2])
    kept, copied = load(first)[0], load(copy)[0]
    assert copied.status == "removed" and kept.fav_count == 2 and "smile" in found_tags(first)
    assert "removed your post 2." in bob.get("/messages") and "A copy of post 1." in bob.get("/messages")
    assert 'class="alike-group"' not in ann.get(f"/b/{b}/alike") and "look very alike" not in ann.get("/reports")
    with SessionLocal() as db:
        assert db.scalar(select(func_count()).select_from(Favourite).where(Favourite.post_id == kept.id)) == 2
    # Not copies, then children.
    c1, c2 = ann.upload(b, "bird", data=_pattern(3)), ann.upload(b, "bird", data=_pattern(3, (600, 450), "JPEG"))
    assert "Post 4" in ann.get(f"/b/{b}/alike") and "Post 5" in ann.get(f"/b/{b}/alike")     # a JPEG of it, smaller
    ann.post(f"/b/{b}/alike", page=f"/b/{b}/alike", action="dismiss", group=[4, 5])
    assert 'class="alike-group"' not in ann.get(f"/b/{b}/alike")
    p1, p2 = ann.upload(b, "fish", data=_pattern(4)), ann.upload(b, "fish", data=_pattern(4, (500, 375)))
    ann.post(f"/b/{b}/alike", page=f"/b/{b}/alike", action="children", keep=6, post=[7], group=[6, 7])
    assert load(p2)[0].parent_id == load(p1)[0].id and 'class="alike-group"' not in ann.get(f"/b/{b}/alike")
    # Pictures from before: fingerprinted and compared when the admin catches up.
    with SessionLocal() as db:
        booru = db.scalar(select(Booru).where(Booru.name == b))
        db.query(LookAlike).filter(LookAlike.booru_id == booru.id).delete()
        db.query(Post).filter(Post.booru_id == booru.id).update({"look": None})
        db.commit()
        done, pairs = alike.catch_up(db, booru, say=lambda _: None)
        assert done == 6 and pairs == 2                      # 4 and 5, 6 and 7; the copy that went isn't counted
        assert alike.distance(alike._signed((1 << 64) - 1), 0) == 64


def found_tags(path):
    post, _ = load(path)
    with SessionLocal() as db:
        return tags.names_of(db, db.get(Post, post.id))


def func_count():
    from sqlalchemy import func
    return func.count()


def test_several_uploads_lead_to_them(ann, bob, guest):
    b = ann.booru()
    ann.upload(b, "old")
    def send(who, booru, *pictures, rating="safe"):
        return who.post(f"/b/{booru}/upload", tags="cat", rating=rating, files=[("picture", (f"{i}.png", p, "image/png")) for i, p in enumerate(pictures)])
    r = send(ann, b, picture(), picture())
    assert r.status_code == 303 and r.headers["location"] == f"/b/{b}/posts/2,3"
    def shown(who, path):
        return re.findall(r'alt="Post (\d+)"', who.get(path))
    assert shown(guest, f"/b/{b}/posts/2,3") == shown(guest, f"/b/{b}/posts/2-3") == shown(guest, f"/b/{b}/posts/3-2") == ["3", "2"]
    assert shown(guest, f"/b/{b}/posts/1,3-9") == ["3", "1"] and found(b, "id:1,3") == [3, 1] and found(b, "id:>=2 -id:3") == [2]
    assert "2 posts</" not in guest.get(f"/b/{b}/posts/2-3") and "2 posts for" in guest.get(f"/b/{b}/posts/2-3")
    guest.get(f"/b/{b}/posts/cat", 404)
    guest.get(f"/b/{b}/posts/2-", 404)
    assert guest.c.get(f"/b/{b}/posts/2.json").json()["id"]                          # the API's address still is the API's
    # Their own are shown whatever the rating, and while they wait; not to others.
    r = send(ann, b, picture(), picture(), rating="explicit")
    assert shown(ann, r.headers["location"]) == ["5", "4"] and shown(guest, r.headers["location"]) == []
    held = ann.booru(policy="review")
    r = send(bob, held, picture(), picture())
    assert shown(bob, r.headers["location"]) == shown(ann, r.headers["location"]) == ["2", "1"] and shown(guest, r.headers["location"]) == []
    assert "They wait for a moderator" in bob.get(r.headers["location"])
    # A look-alike is pointed out, and the booru's name leads to its posts.
    alike = ann.booru()
    ann.upload(alike, "cat", data=_pattern(11))
    r = send(ann, alike, _pattern(11, (320, 240)), _pattern(12))
    page = ann.get(r.headers["location"])
    assert f'<a href="/b/{alike}/2">Post 2</a> looks like <a href="/b/{alike}/1">post 1</a>' in page
    assert f'<a class="brand" href="/b/{alike}/posts">' in page


def test_newest_from_following(ann, bob, guest):
    mine, other = ann.booru(), ann.booru()
    one, two = ann.upload(mine, "cat"), ann.upload(other, "cat")
    front = bob.get("/")
    assert "Newest pictures" in front and "Newest from following" not in front              # follows none: as for guests
    bob.post(f"/b/{mine}/follow", action="follow")
    front = bob.get("/")
    assert "Newest from following" in front and "Newest pictures" not in front and 'href="/posts?q=in:here"' in front
    assert f'href="{one}"' in front and f'href="{two}"' not in front
    page = bob.get("/posts?q=in:following cat")
    assert f'href="{one}?' in page and f'href="{two}?' not in page and "feed.atom" not in page
    page = bob.get("/posts?q=in:here")
    assert "<h1>Newest from every booru here</h1>" in page and f'href="{one}?' in page and f'href="{two}?' in page
    assert f'href="{two}?' not in bob.get("/posts?q=-in:here")
    assert "to see the boorus you follow" in guest.get("/posts?q=in:following") and "Newest from following" not in guest.get("/")
    bob.post(f"/b/{mine}/follow", action="unfollow")
    assert "Newest pictures" in bob.get("/")
    empty = ann.booru()
    bob.post(f"/b/{empty}/follow", action="follow")
    assert "Nothing to show from the boorus you follow yet." in bob.get("/")


def test_votes_on_comments(admin, ann, bob, guest):
    b = ann.booru()
    one = ann.upload(b, "cat")
    ann.post(f"{one}/comment", text="Lovely cat")
    c = int(re.search(r'id="c(\d+)"', ann.get(one)).group(1))
    vote = lambda who, value, status=303: who.post(f"{one}/comments/{c}/vote", page="/help", value=str(value))
    assert "Vote this comment up" in bob.get(one) and "Vote this comment" not in ann.get(one) and "Vote this comment" not in guest.get(one)
    r = vote(bob, 1)
    assert r.status_code == 303 and r.headers["location"] == f"{one}#c{c}"
    assert 'aria-pressed="true" title="Vote this comment up"' in bob.get(one) and "Score 1<" in guest.get(one)
    assert vote(ann, 1).status_code == 400 and vote(bob, 5).status_code == 400                # not one's own
    assert guest.c.post(f"{one}/comments/{c}/vote", data={"value": "1"}).status_code in (303, 403)
    other = ann.upload(b, "dog")
    assert bob.post(f"{other}/comments/{c}/vote", page="/help", value="1").status_code == 404
    vote(bob, -1)
    vote(admin, 1)
    assert "score 0" in guest.get(f"/b/{b}/comments")
    vote(bob, 0)
    assert "Score 1<" in guest.get(one)
    # Far enough down, it's folded.
    from fedibooru.models import Comment
    vote(admin, -1)
    assert "Show comment" not in guest.get(one)
    with SessionLocal() as db:
        db.get(Comment, c).down_votes = 3
        db.commit()
    assert "Voted down (score -3). Show comment" in guest.get(one) and "Show comment" in guest.get(f"/b/{b}/comments")
    # Cleaning up takes votes back, and so does removing the comment.
    with SessionLocal() as db:
        db.get(Comment, c).down_votes = 1
        db.commit()
    vote(bob, 1)
    assert "1 vote" in ann.get(f"/b/{b}/cleanup?who={bob.name}")
    ann.post(f"/b/{b}/cleanup?who={bob.name}", page=f"/b/{b}/cleanup?who={bob.name}", reason="Spam")
    assert "Score -1<" in guest.get(one)
    ann.post(f"/comments/{c}/remove", page=one)
    assert vote(admin, 1).status_code == 404
    with SessionLocal() as db:
        from fedibooru.models import CommentVote
        assert db.get(Comment, c).score == 0 and not db.scalar(select(CommentVote).where(CommentVote.comment_id == c))


def test_comment_votes_go_with_the_voter_and_through_the_api(ann, bob, guest):
    from fedibooru import accounts
    from fedibooru.models import Comment
    b = ann.booru()
    one = ann.upload(b, "cat")
    ann.post(f"{one}/comment", text="Lovely cat")
    c = int(re.search(r'id="c(\d+)"', ann.get(one)).group(1))
    bob.post("/settings/api-key", page="/settings")
    auth = {"login": bob.name, "api_key": re.search(r"Your new API key is (\S+) ", bob.get("/settings")).group(1)}
    votes = f"/b/{b}/comments/{c}/votes.json"
    r = guest.c.post(votes, params=auth, data={"score": "up"})
    assert r.status_code == 200 and (r.json()["score"], r.json()["up_score"]) == (1, 1)
    assert guest.c.delete(votes, params=auth).json()["score"] == 0
    assert guest.c.post(votes, params=auth, data={"score": "down"}).json()["down_score"] == -1
    assert guest.c.post(f"/b/{b}/comments/{c}/votes.json", data={"score": "1"}).status_code in (401, 403)
    with SessionLocal() as db:
        accounts.forget(db, db.scalar(select(User).where(User.username == bob.name)))
        db.commit()
        assert db.get(Comment, c).down_votes == 0


def suggest(who, b, kind, first, second, reason="They're the same thing"):
    return who.post(f"/b/{b}/suggestions", page="/help", kind=kind, first=first, second=second, reason=reason)


def test_suggested_aliases(admin, ann, bob, guest):
    b = ann.booru()
    post = ann.upload(b, "kitty")
    ann.upload(b, "dog")
    r = suggest(bob, b, "alias", "Kitty", "cat")
    assert r.status_code == 303
    path = r.headers["location"]
    for first, second, reason, says in (("kitty", "cat", "Again", "suggested already"), ("x", "x", "Same", "alias for itself"),
                                        ("a b", "c", "Two tags", "Give one tag"), ("puppy", "dog", "", "Say why")):
        r = suggest(bob, b, "alias", first, second, reason)
        assert r.status_code == 400 and says in r.text and f'value="{first}"' in r.text       # the form keeps what they typed
    page = html.unescape(guest.get(path))
    assert "They're the same thing" in page and "1 post now" in page and "Log in to vote" in page and "Turn down" not in page
    assert "kitty → cat" in guest.get(f"/b/{b}/suggestions") and "Suggested alias" in guest.get(f"/b/{b}/wiki/kitty")
    assert "See 1 suggestion<" in guest.get(f"/b/{b}/aliases")
    # Votes and discussion; the votes decide nothing.
    assert bob.post(f"{path}/vote", page="/help", value="1").status_code == 400                # not one's own
    admin.post(f"{path}/vote", page="/help", value="1")
    ann.post(f"{path}/vote", page="/help", value="-1")
    assert "<strong>1</strong> for, <strong>1</strong> against" in guest.get(path)
    ann.post(f"{path}/vote", page="/help", value="0")
    assert "<strong>1</strong> for, <strong>0</strong> against" in guest.get(path) and load(post)[1] == ["kitty"]
    bob.post(f"{path}/comment", page="/help", text="Nobody searches for kitty")
    ann.post(f"{path}/comment", page="/help", text="Hmm")
    talk = re.findall(r'id="c(\d+)"', guest.get(path))
    assert len(talk) == 2 and "Nobody searches for kitty" in guest.get(path)
    assert bob.post(f"{path}/comments/{talk[1]}/remove", page="/help").status_code == 403
    ann.post(f"{path}/comments/{talk[0]}/remove", page="/help")
    assert "Nobody searches" not in guest.get(path)
    # A moderator decides, and bob is told.
    assert "suggested." in ann.get("/reports") and "Approve and change 1 post" in ann.get(path)
    bob.post(f"{path}/decide", page="/help", action="approve")
    assert load(post)[1] == ["kitty"]
    ann.post(f"{path}/decide", page="/help", action="approve", note="Good idea")
    assert load(post)[1] == ["cat"] and "1 post was changed" in ann.get(path)
    told = bob.get("/messages")
    assert "approved the alias you suggested" in told and "They said: Good idea" in told
    assert "suggested." not in ann.get("/reports") and "None waiting" in guest.get(f"/b/{b}/suggestions")
    assert "Approved" in guest.get(f"/b/{b}/suggestions?closed=true")
    assert bob.post(f"{path}/comment", page="/help", text="Thanks").status_code == 400         # it's over
    other = ann.booru()
    guest.get(path.replace(f"/b/{b}/", f"/b/{other}/"), 404)


def test_suggested_implications(ann, bob, guest):
    b = ann.booru()
    ann.upload(b, "kitten")
    ann.upload(b, "kitten cat")
    path = suggest(bob, b, "implication", "kitten", "cat").headers["location"]
    assert "1 post now" in guest.get(path)                                                     # the other has it already
    ann.post(f"{path}/decide", page="/help", action="decline")
    assert "Say why" in ann.get(path) and "None waiting" not in guest.get(f"/b/{b}/suggestions")
    ann.post(f"{path}/decide", page="/help", action="decline", note="Too broad")
    assert "Turned down by" in guest.get(path) and found(b, "cat") == [2]
    assert "turned down the implication you suggested" in bob.get("/messages") and "Why: Too broad" in bob.get("/messages")
    assert "turned down the suggested implication" in guest.get("/log")
    # Taking one back, and one that a moderator makes themself.
    mine = suggest(bob, b, "implication", "kitten", "cat").headers["location"]
    bob.post(f"{mine}/decide", page="/help", action="withdraw")
    assert "Taken back" in guest.get(mine)
    again = suggest(bob, b, "implication", "kitten", "cat").headers["location"]
    ann.post(f"/b/{b}/aliases", page=f"/b/{b}/aliases", action="implication", first="kitten", second="cat")
    assert "Approved by" in guest.get(again) and found(b, "cat") == [2, 1]
    # One that can't be made any more stays, and says why.
    late = suggest(bob, b, "alias", "doggy", "dog").headers["location"]
    ann.post(f"/b/{b}/aliases", page=f"/b/{b}/aliases", action="alias", first="dog", second="hound")
    ann.post(f"{late}/decide", page="/help", action="approve")
    page = ann.get(late)
    assert "is itself an alias" in page and "Turn down" in page


def test_who_may_suggest(admin, ann, bob, guest):
    held = ann.booru(policy="review")
    r = suggest(bob, held, "alias", "kitty", "cat")
    assert r.status_code == 403 and "Once one has been approved" in r.text                      # newcomers are known first
    ann.upload(held, "kitty")
    path = suggest(ann, held, "alias", "kitty", "cat").headers["location"]
    assert bob.post(f"{path}/vote", page="/help", value="1").status_code == 403
    assert guest.c.post(f"{path}/vote", data={"value": "1"}).status_code in (303, 403)
    b = ann.booru()
    path = suggest(ann, b, "alias", "kitty", "cat").headers["location"]
    spam = suggest(bob, b, "alias", "buy", "now", "Cheap things").headers["location"]
    bob.post(f"{path}/vote", page="/help", value="1")
    bob.post(f"{path}/comment", page="/help", text="buy now")
    assert "3</strong> taken back" in re.sub(r"(\d+) suggested tag rules, or comments and votes on them,", r"\1", ann.get(f"/b/{b}/cleanup?who={bob.name}"))
    ann.post(f"/b/{b}/cleanup?who={bob.name}", page=f"/b/{b}/cleanup?who={bob.name}", reason="Spam", stop_them="true")
    page = guest.get(path)
    assert "buy now" not in page and "<strong>0</strong> for" in page and "Turned down" in guest.get(spam)
    assert suggest(bob, b, "alias", "x", "y").status_code == 403                                # banned


def test_trust_is_earned_and_lost(ann, bob, guest):
    b = ann.booru(policy="review")
    page = lambda: html.unescape(bob.get(f"/b/{b}/upload"))
    status = lambda path: load(path)[0].status
    def removed(path, **more):
        ann.post(f"{path}/remove", page="/help", reason="Blurry", **more)
    assert "After 3 approved posts, yours won't wait" in page() and "up to 5 waiting at once" in page()
    first = bob.upload(b)
    assert "You have 1 of up to 5 waiting" in page() and "New to this booru" in ann.get(f"/b/{b}/review")
    ann.post(f"{first}/approve")
    assert "After 2 more approved posts" in page() and "You can have up to 6" in page()
    for _ in range(2):
        ann.post(f"{bob.upload(b)}/approve")
    assert "before they're shown" not in page()
    # Two removed ones are forgiven, and so are any that they remove themselves.
    live = [bob.upload(b) for _ in range(5)]
    assert {status(p) for p in live} == {"live"}
    removed(live[0])
    removed(live[1])
    bob.post(f"{live[2]}/remove", page="/help")
    assert status(bob.upload(b)) == "live"
    removed(live[3])                                                       # the third of the last eight
    assert "because 3 of your last 8 were removed" in page()
    waits = bob.upload(b)
    assert status(waits) == "held"
    review = ann.get(f"/b/{b}/review")
    assert "5 posts of theirs are up here, and 3 of their last 8 were removed" in review
    more = int(re.search(r"After (\d+) more approved", page()).group(1))
    for i in range(more):                                                  # earned back, as soon as the page said
        assert status(waits) == "held"
        ann.post(f"{waits}/approve", page="/help")
        waits = bob.upload(b)
    assert status(waits) == "live" and "before they're shown" not in page()


def test_trust_ignores_copies_and_open_boorus(ann, bob):
    b, data = ann.booru(policy="review"), _pattern(41)
    ann.post(f"/b/{b}/role", page="/help", who=bob.name, role="approved")
    for _ in range(4):                                                     # approved by hand: trusted whatever happens
        ann.post(f"{bob.upload(b)}/remove", page="/help", reason="No")
    assert load(bob.upload(b))[0].status == "live"
    ann.post(f"/b/{b}/role", page="/help", who=bob.name, role="")
    assert load(bob.upload(b))[0].status == "held"
    open_one = ann.booru(policy="anyone")
    for _ in range(4):
        ann.post(f"{bob.upload(open_one)}/remove", page="/help", reason="No")
    assert load(bob.upload(open_one))[0].status == "live"
    copies = ann.booru(policy="anyone")
    ann.upload(copies, "cat", data=data)
    copy = bob.upload(copies, "cat", data=_pattern(41, (320, 240)))
    ann.post(f"/b/{copies}/alike", page=f"/b/{copies}/alike", action="remove", keep="1", post=["2"], group=["1", "2"])
    assert load(copy)[0].status == "removed" and not load(copy)[0].taken_down


def test_a_newcomer_cannot_fill_the_queue(ann, bob):
    b = ann.booru(policy="review")
    waiting = [bob.upload(b) for _ in range(5)]
    assert "as many as you can have" in bob.get(f"/b/{b}/upload")
    r = bob.post(f"/b/{b}/upload", tags="x", rating="safe", files={"picture": ("x.png", picture(), "image/png")})
    assert r.status_code == 429 and "waiting for a moderator here" in r.text
    ann.post(f"{waiting[0]}/remove", page="/help", reason="Blurry")        # one fewer waits, and one fewer may
    bob.upload(b, status=429)
    ann.post(f"{waiting[1]}/approve", page="/help")
    bob.upload(b)
    ann.upload(b)                                                          # moderators aren't held to it


# ---- subdomains ----------------------------------------------------------------------------------------


@pytest.fixture
def short(ann, monkeypatch):
    """A browser on a server with subdomains, and a booru there."""
    monkeypatch.setattr(settings, "base_url", "http://booru.test")
    red = ann.booru(f"red_hat{next(_n)}")
    post = ann.upload(red, "cat")
    monkeypatch.setattr(settings, "subdomains", True)
    with TestClient(create_app(), base_url="http://booru.test", follow_redirects=False) as c:
        yield c, red, f"http://{red.replace('_', '-')}.booru.test", post.split("?")[0].rsplit("/", 1)[1]


def test_a_booru_at_its_subdomain(short):
    c, red, at, n = short
    page = c.get(f"{at}/{n}")
    assert page.status_code == 200 and int(page.headers["content-length"]) == len(page.content)
    assert f'<link rel="canonical" href="{at}/{n}">' in page.text
    assert 'href="/posts"' in page.text and not re.search(r'(href|src|action)="/b/', page.text)       # its own links are short
    assert 'href="http://booru.test/about"' in page.text                       # the site's lead there
    assert 'src="/static/site.js' in page.text and c.get(f"{at}/static/site.js").status_code == 200
    assert c.get(re.search(r'src="(/(?:file|thumb)/[^"]+)"', page.text)[1]).status_code == 200
    for path in ("/", "/posts", "/posts?q=cat", "/tags", "/about", "/comments", "/pools", "/stats", "/feed.atom", "/posts.json", "/style.css"):
        assert c.get(at + path).status_code == c.get(f"/b/{red}{path}".rstrip("/")).status_code == 200, path
    assert c.get(f"{at}/random").headers["location"] == f"/{n}"
    assert c.get(f"{at}/999").status_code == 404
    # The long address still answers what isn't a browser.
    long = c.get(f"/b/{red}/{n}")
    assert long.status_code == 200 and f'href="/b/{red}/posts"' in long.text and f'href="{at}/{n}"' in long.text


def test_subdomains_send_the_rest_to_the_main_address(short):
    c, red, at, n = short
    def leads(url, **headers):
        r = c.get(url, headers=headers)
        assert r.status_code == 302, (url, r.status_code)
        return r.headers["location"]
    assert leads(f"{at}/b/{red}/{n}?q=cat") == f"/{n}?q=cat"
    assert leads(f"{at}/b/{red}") == "/"
    for path in ("/messages", "/u/ann", "/b/other/3", "/help", "/.well-known/webfinger?resource=acct:x@booru.test", f"/b/{red}//evil.test"):
        assert leads(at + path) == f"http://booru.test{path}"
    for host in ("www", "a.b", "-x", "x-", "xn--p1ai"):
        assert leads(f"http://{host}.booru.test/posts") == "http://booru.test/posts"
    # Other servers only ever see the ids.
    for path, long in ((f"/{n}", f"/b/{red}/{n}"), ("/", f"/b/{red}"), (f"/b/{red}/{n}", f"/b/{red}/{n}")):
        assert leads(at + path, accept="application/activity+json") == f"http://booru.test{long}"
    assert c.get(f"/b/{red}/{n}", headers={"accept": "application/activity+json"}).json()["id"] == f"http://booru.test/b/{red}/{n}"
    assert c.get("http://elsewhere.test/posts").status_code == 200


def test_browsers_are_sent_to_the_subdomain(short, ann):
    c, red, at, n = short
    browser = {"accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
    def get(url):
        return c.get(url, headers=browser)
    for long, there in (("", "/"), (f"/{n}", f"/{n}"), ("/posts?q=cat%20dog", "/posts?q=cat%20dog"), ("/posts", "/posts"), ("/tags", "/tags")):
        r = get(f"/b/{red}{long}")
        assert r.status_code == 302 and r.headers["location"] == at + there, long
        assert "accept" in r.headers["vary"].lower() and get(at + there).status_code == 200        # and no going round in circles
    # These have no page at the subdomain, or aren't a booru here.
    for path in (f"/b/{red}/nothing", f"/b/{red}//evil.test", "/b/cats@elsewhere.test", "/b/www", "/b/x"):
        assert get(path).status_code == 404, path
    # Software gets the long address itself, and so does anything that isn't a page.
    assert c.get(f"/b/{red}/{n}", headers={"accept": "text/html, application/activity+json"}).json()["id"].endswith(f"/b/{red}/{n}")
    for accept in ("*/*", "application/json", "text/css,*/*;q=0.1"):
        assert c.get(f"/b/{red}/posts.json", headers={"accept": accept}).status_code == 200
    # The main site's links go straight there, and so do another booru's.
    page = get("/posts")
    assert f'href="{at}/{n}' in page.text and not re.search(r'href="/b/[a-z0-9_]+["/?]', page.text)
    assert int(page.headers["content-length"]) == len(page.content)
    assert subdomains.outward("other", f"/b/{red}/{n}") == f"{at}/{n}"
    assert subdomains.outward("other", "/b/cats@elsewhere.test") == "http://booru.test/b/cats@elsewhere.test"


def test_one_login_counts_at_every_subdomain(short, ann):
    c, red, at, n = short
    login = html.unescape(re.search(r'href="(http://booru.test/login[^"]+)"', c.get(f"{at}/{n}").text)[1])
    form = c.get(login)
    assert "form-action 'self' http://booru.test http://*.booru.test;" in form.headers["content-security-policy"]
    back = re.search(r'name="next" value="([^"]+)"', form.text)[1]
    r = c.post("/login", data={"csrf": csrf_of(form.text), "username": ann.name, "password": "correct horse", "next": back})
    assert r.status_code == 303 and r.headers["location"] == f"{at}/{n}"
    assert "domain=booru.test" in r.headers["set-cookie"].lower()
    page = c.get(f"{at}/{n}").text
    assert ann.name in page and 'action="/logout"' in page
    # Forms work in place, and stay there.
    token = csrf_of(page)
    r = c.post(f"{at}/{n}/comment", data={"csrf": token, "text": "Hello from the subdomain"})
    assert r.status_code == 303 and r.headers["location"].startswith(f"/{n}")
    assert "Hello from the subdomain" in c.get(f"{at}/{n}").text
    r = c.post(f"{at}/upload", data={"csrf": token, "tags": "dog", "rating": "safe"}, files={"picture": ("x.png", picture(), "image/png")})
    assert r.status_code == 303 and re.match(r"/\d+", r.headers["location"])
    assert c.post(f"{at}/theme", data={"csrf": token, "theme": "dark", "back": f"/b/{red}/{n}"}).headers["location"] == f"/{n}"
    assert c.post(f"{at}/logout", data={"csrf": token}).status_code == 303
    assert ann.name not in c.get(f"{at}/posts").text.split("</header>")[0]


def test_where_a_login_may_lead(short):
    from fedibooru.web.deps import safe_path
    c, red, at, n = short
    assert safe_path(f"{at}/3") == f"{at}/3"
    for bad in ("http://evil.test/", "http://booru.test.evil.test/", "http://x.booru.test@evil.test/", "http://x.booru.test\\@evil.test/",
                "https://x.booru.test/", "http://evil.test/.booru.test/", "http://x.booru.test:81/", "//evil.test", "http://x.booru.test/\n"):
        assert safe_path(bad) == "/", bad
    assert subdomains.outward(red, f"/b/{red}//evil.test") == f"http://booru.test/b/{red}//evil.test"
    assert subdomains.outward(red, f"/b/{red}/\\evil.test").startswith("http://booru.test/")


def test_names_kept_from_boorus(ann, admin):
    assert "could be mistaken for the server" in ann.post("/new-booru", name="www", title="W", upload_policy="anyone", max_rating="safe").text
    assert subdomains.origin("cats") is None                       # off unless it's turned on
    assert "canonical" not in ann.get(ann.upload(ann.booru(), "cat"))
