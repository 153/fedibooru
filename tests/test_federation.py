"""Two real servers talking over HTTP. Ann's booru is on a; bob is on b. A third, c, plays servers that lie and Mastodon."""

import hashlib
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import pytest

from conftest import csrf_of, picture

AP = {"Accept": "application/activity+json"}
PUBLIC = "https://www.w3.org/ns/activitystreams#Public"


def wait_for(check, what="something", seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if value := check():
            return value
        time.sleep(0.1)
    raise AssertionError(f"waited {seconds}s for {what}")


class Server:
    def __init__(self, name, folder, **env):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.name, self.domain = name, f"127.0.0.1:{self.port}"
        self.base, self.db = f"http://{self.domain}", os.path.join(folder, f"{name}.db")
        self.logfile = open(os.path.join(folder, f"{name}.log"), "ab")
        self.env = {**os.environ, "FEDIBOORU_DB": self.db, "FEDIBOORU_BASE_URL": self.base, "FEDIBOORU_SECRET": name,
                    "FEDIBOORU_FILES": os.path.join(folder, f"{name}-files"), "FEDIBOORU_DELIVERY": "1",
                    "FEDIBOORU_ALLOW_PRIVATE": "1", "FEDIBOORU_RETRY_BASE": "0.3", "FEDIBOORU_RESEND_AFTER": "2",
                    "FEDIBOORU_PORT": str(self.port), **env}
        self.people = {}
        self.start()

    def start(self):
        self.process = subprocess.Popen([sys.executable, "-m", "fedibooru", "serve"], env=self.env,
                                        cwd=Path(__file__).parent.parent, stdout=self.logfile, stderr=self.logfile)

    def ready(self):
        def up():
            try:
                return httpx.get(f"{self.base}/about").status_code == 200
            except httpx.HTTPError:
                return False
        wait_for(up, f"{self.name} to start", 40)

    def stop(self):
        self.process.kill()
        self.process.wait()

    def sql(self, query, *args):
        con = sqlite3.connect(self.db, timeout=20)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(query, args).fetchall()
            con.commit()
            return rows
        finally:
            con.close()

    def post(self, booru, number):
        """What this server holds of a post: its row and its tags."""
        name, _, domain = booru.partition("@")
        rows = self.sql("SELECT p.* FROM posts p JOIN boorus b ON b.id=p.booru_id WHERE b.name=? AND b.domain=? AND p.number=?",
                        name, domain or self.domain, number)
        if not rows:
            return None
        tags = self.sql("SELECT t.name, t.type FROM tags t JOIN post_tags x ON x.tag_id=t.id WHERE x.post_id=?", rows[0]["id"])
        return {**rows[0], "tags": {t["name"]: t["type"] for t in tags}}


class Person:
    def __init__(self, server, name):
        self.server, self.name, self.id = server, name, f"{server.base}/u/{name}"
        self.c = httpx.Client(base_url=server.base, timeout=30)
        assert self.post("/register", username=name, password="correct horse", agree="true").status_code == 303
        server.people[name] = self

    def get(self, path, status=200):
        r = self.c.get(path, follow_redirects=True)
        assert r.status_code == status, (path, r.status_code, r.text[-1500:])
        return r.text

    def post(self, path, files=None, **data):
        data["csrf"] = csrf_of(self.c.get("/help").text)
        return self.c.post(path, data=data, files=files)

    def booru(self, name, policy="anyone", rating="safe"):
        assert self.post("/new-booru", name=name, title=name.title(), upload_policy=policy, max_rating=rating).status_code == 303
        return f"{name}@{self.server.domain}"

    def upload(self, booru, tags="", rating="safe", data=None, **more):
        r = self.post(f"/b/{booru}/upload", tags=tags, rating=rating, files={"picture": ("x.png", data or picture(), "image/png")}, **more)
        assert r.status_code == 303, r.text[-1500:]
        return r.headers["location"]

    def sent(self, *statuses):
        """The last thing this person proposed, once it's been answered like this."""
        def last():
            row = self.server.sql("SELECT p.* FROM proposals p JOIN users u ON u.id=p.author_id WHERE u.ap_id=? ORDER BY p.id DESC LIMIT 1", self.id)[0]
            return row if row["status"] in statuses else None
        return wait_for(last, f"{self.name}'s proposal to be {statuses}")

    def follow(self, booru):
        assert self.post(f"/b/{booru}/follow", action="follow").status_code == 303
        wait_for(lambda: self.server.sql("SELECT f.id FROM follows f JOIN users u ON u.id=f.user_id JOIN boorus b ON b.id=f.booru_id "
                                         "WHERE f.accepted AND u.ap_id=? AND b.name=?", self.id, booru.split("@")[0]), "the follow")


@pytest.fixture(scope="module")
def servers():
    folder = tempfile.mkdtemp(prefix="fedibooru-fed-")
    made = [Server("a", folder), Server("b", folder), Server("c", folder, FEDIBOORU_MAX_RATING="safe")]
    for s in made:
        s.ready()
    yield made
    for s in made:
        s.stop()
    for s in made:
        s.logfile.close()
        text = Path(folder, f"{s.name}.log").read_text(errors="replace")
        assert "Traceback" not in text, text[max(0, text.index("Traceback") - 300):][:4000]


def person(server, name):
    return server.people.get(name) or Person(server, name)


@pytest.fixture
def ann(servers):
    return person(servers[0], "ann")


@pytest.fixture
def bob(servers):
    return person(servers[1], "bob")


@pytest.fixture
def eve(servers):
    return person(servers[2], "eve")


def signed(who_id, server, activity, to):
    """Send an activity straight from someone's server, bypassing its own checks."""
    from fedibooru.ap.signatures import sign_request
    key = (server.sql("SELECT private_key_pem k FROM users WHERE ap_id=?", who_id)
           or server.sql("SELECT private_key_pem k FROM boorus WHERE ap_id=?", who_id))[0]["k"]
    body = json.dumps(activity).encode()
    return httpx.post(to, content=body, headers=sign_request("POST", to, f"{who_id}#main-key", key, body=body,
                                                             extra_headers={"Content-Type": "application/activity+json"})).status_code


def test_the_whole_story(servers, ann, bob):
    """DESIGN.md, section 8: what stage 1 has to be able to do."""
    a, b, _ = servers
    cats = ann.booru("cats", policy="review")
    ann.upload("cats", "cat artist:mei", description="An old one", source="https://example.com/1")
    assert "/b/cats@" in bob.get(f"/b/{cats}")                     # opening it copies what's there
    copy = b.post(cats, 1)
    assert copy["tags"] == {"cat": "general", "mei": "artist"} and copy["description"] == "An old one"
    assert bob.c.get(f"/thumb/{copy['id']}").headers["content-type"] == "image/webp"
    bob.follow(cats)

    ann.upload("cats", "dog")                                      # arrives by itself
    wait_for(lambda: b.post(cats, 2), "post 2 on b")
    assert b.post(cats, 2)["tags"] == {"dog": "general"}

    data = picture()
    bob.upload(cats, "kitten series:pets", data=data)              # held, then approved
    bob.sent("held")
    assert a.post("cats", 3)["status"] == "held" and b.post(cats, 3) is None
    ann.post("/b/cats/3/approve")
    bob.sent("accepted")
    wait_for(lambda: b.post(cats, 3), "bob's post on b")
    assert hashlib.sha256(httpx.get(b.post(cats, 3)["file_url"]).content).hexdigest() == a.post("cats", 3)["sha256"]
    assert a.post("cats", 3)["tags"] == {"kitten": "general", "pets": "series"}
    assert not b.sql("SELECT 1 FROM proposals WHERE file IS NOT NULL")
    assert "bob" in ann.get("/b/cats/3") and "@127.0.0.1" in ann.get("/b/cats/3")

    r = bob.post(f"/b/{cats}/1/edit", tags="cat artist:mei sleepy", before="cat artist:mei")     # tags
    assert r.status_code == 303
    bob.sent("accepted")
    assert a.post("cats", 1)["tags"] == {"cat": "general", "mei": "artist", "sleepy": "general"} == b.post(cats, 1)["tags"]
    assert "bob" in ann.get("/b/cats/1/history")

    bob.post(f"/b/{cats}/3/comment", text="Look, >>1 again")       # comments, both ways
    wait_for(lambda: "Look," in httpx.get(f"{a.base}/b/cats/3").text, "bob's comment on a")
    wait_for(lambda: b.sql("SELECT 1 FROM comments WHERE status='shown' AND text LIKE 'Look%'"), "a's answer")
    ann.post("/b/cats/3/comment", text="Lovely")
    wait_for(lambda: "Lovely" in bob.get(f"/b/{cats}/3"), "ann's comment on b")

    bob.post(f"/b/{cats}/2/favourite", action="add")               # favourites
    wait_for(lambda: a.post("cats", 2)["fav_count"] == 1, "the favourite")
    bob.post(f"/b/{cats}/2/favourite", action="remove")
    wait_for(lambda: a.post("cats", 2)["fav_count"] == 0, "its end")

    ann.post("/b/cats/3/remove", reason="Wrong booru")             # gone everywhere
    wait_for(lambda: b.post(cats, 3)["status"] == "removed", "the removal on b")
    bob.get(f"/b/{cats}/3", 410)
    assert httpx.get(f"{a.base}/b/cats/3", headers=AP).status_code == 410


def test_refusals_are_explained(servers, ann, bob):
    a, _, _ = servers
    club = ann.booru("club", policy="approved")
    ann.upload("club", "x")
    bob.upload(club, "y")
    assert "approved" in bob.sent("refused")["note"]
    bob.post(f"/b/{club}/1/edit", tags="x y", before="x")
    assert "approved" in bob.sent("refused")["note"]
    assert a.post("club", 1)["tags"] == {"x": "general"} and "not accepted" in bob.get("/sent")
    ann.post("/b/club/role", who=f"bob@{bob.server.domain}", role="approved")
    data = picture()
    bob.upload(club, "y", data=data)
    bob.sent("accepted")
    again = bob.post(f"/b/{club}/upload", rating="safe", files={"picture": ("x.png", data, "image/png")})
    assert again.status_code == 409
    ann.post("/b/club/role", who=f"bob@{bob.server.domain}", role="banned")
    bob.upload(club, "z")
    assert "banned" in bob.sent("refused")["note"]


def test_own_upload_can_be_taken_back(servers, ann, bob):
    a, b, _ = servers
    mine = ann.booru("mine")
    bob.upload(mine, "x")
    bob.sent("accepted")
    bob.post(f"/b/{mine}/1/remove")
    wait_for(lambda: a.post("mine", 1)["status"] == "removed", "the removal on a")
    wait_for(lambda: b.post(mine, 1)["status"] == "removed", "the removal on b")


def test_a_server_that_is_away(servers, ann, bob):
    a, b, _ = servers
    away = ann.booru("away")
    ann.upload("away", "x")
    bob.get(f"/b/{away}")
    a.stop()
    try:
        bob.upload(away, "sent while away")
        assert "x" in bob.get(f"/b/{away}")                        # the copy still shows
    finally:
        a.start()
        a.ready()
    bob.sent("accepted")
    assert a.post("away", 2)["tags"].keys() == {"sent", "while", "away"}


def test_older_posts_are_copied(servers, ann, bob):
    a, b, _ = servers
    ann = person(a, "ben")                                         # there's a limit on uploads for each person
    big = ann.booru("big")
    for i in range(55):                                            # more than one page of 50
        ann.upload("big", f"n{i}")
    bob.get(f"/b/{big}")
    bob.follow(big)
    wait_for(lambda: len(b.sql("SELECT p.id FROM posts p JOIN boorus b ON b.id=p.booru_id WHERE b.name='big'")) == 55, "all 55 posts")
    assert [int(n) for n in re.findall(rf'title="Post (\d+)', bob.get(f"/b/{big}/posts"))][:3] == [55, 54, 53]


def test_ratings_stop_at_the_border(servers, ann, bob, eve):
    """c only allows safe posts, so it never keeps others."""
    a, b, c = servers
    mixed = ann.booru("mixed", rating="explicit")
    eve.get(f"/b/{mixed}")
    eve.follow(mixed)
    bob.get(f"/b/{mixed}")
    bob.follow(mixed)
    ann.upload("mixed", "a1", "explicit")
    ann.upload("mixed", "a2", "safe")
    wait_for(lambda: c.post(mixed, 2), "the safe post on c")
    assert c.post(mixed, 1) is None
    wait_for(lambda: b.post(mixed, 1), "the explicit post on b")
    bob.get(f"/b/{mixed}/1", 403)
    note = httpx.get(f"{a.base}/b/mixed/1", headers=AP).json()
    assert note["sensitive"] is True and note["rating"] == "explicit"
    ann.post("/b/mixed/2/edit", tags="a2", before="a2", rating="explicit")
    wait_for(lambda: c.post(mixed, 2)["status"] == "removed", "c to drop it")


def test_reports_reach_the_home_server(servers, ann, bob):
    a, _, _ = servers
    told = ann.booru("told")
    ann.upload("told", "x")
    bob.get(f"/b/{told}/1")
    bob.post(f"/b/{told}/1/report", kind="copyright", text="That's mine")
    wait_for(lambda: a.sql("SELECT 1 FROM reports WHERE text LIKE '%mine%'"), "the report")
    assert "bob" not in ann.get("/reports")


def test_what_mastodon_sees(servers, ann, eve):
    """Plain ActivityPub: a follower gets a boost of a Note with the picture, and can answer and like it."""
    a, _, c = servers
    show = ann.booru("show")
    found = httpx.get(f"{a.base}/.well-known/webfinger", params={"resource": f"acct:{show}"}).json()
    actor = httpx.get(next(x["href"] for x in found["links"] if x["rel"] == "self"), headers=AP).json()
    assert actor["type"] == "Group" and actor["inbox"] and actor["publicKey"]["publicKeyPem"].startswith("-----BEGIN PUBLIC")
    ann.upload("show", "cat red_hat", description="Hello")
    note = httpx.get(f"{a.base}/b/show/1", headers=AP).json()
    assert note["type"] == "Note" and note["attributedTo"] == ann.id and note["to"] == [PUBLIC]
    assert note["attachment"][0]["mediaType"] == "image/png" and httpx.get(note["attachment"][0]["url"]).status_code == 200
    assert {t["name"] for t in note["tag"]} == {"#cat", "#red_hat"} and "<p>Hello</p>" in note["content"]
    outbox = httpx.get(actor["outbox"] + "?page=1").json()
    assert outbox["orderedItems"][0]["object"] == note["id"]

    # An answer as Mastodon writes it: no property of ours, and a mention at the start. Eve's server stands in for Mastodon's.
    answer = {"id": f"{c.base}/comment/from-elsewhere", "type": "Note", "attributedTo": eve.id, "inReplyTo": note["id"], "to": [PUBLIC],
              "content": '<p><span class="h-card"><a href="x">@<span>ann</span></a></span> Nice <script>alert(1)</script>hat</p>'}
    create = {"id": f"{c.base}/activities/1", "type": "Create", "actor": eve.id, "object": answer}
    assert signed(eve.id, c, create, f"{a.base}/inbox") == 202
    assert "<p>Nice hat</p>" in ann.get("/b/show/1")
    private = {**answer, "id": f"{c.base}/comment/private", "to": [ann.id], "content": "psst"}
    signed(eve.id, c, {**create, "id": f"{c.base}/activities/2", "object": private}, f"{a.base}/inbox")
    assert "psst" not in ann.get("/b/show/1")
    signed(eve.id, c, {"id": f"{c.base}/likes/1", "type": "Like", "actor": eve.id, "object": note["id"]}, f"{a.base}/inbox")
    assert a.post("show", 1)["fav_count"] == 1

    # A booru's blocked words stop comments from elsewhere too.
    ann.post("/b/show/switches", notice="", blocked_words="frogs")
    frogs = {**answer, "id": f"{c.base}/comment/frogs", "content": "<p>Buy FROGS</p>"}
    signed(eve.id, c, {**create, "id": f"{c.base}/activities/3", "object": frogs}, f"{a.base}/inbox")
    assert "Buy FROGS" not in ann.get("/b/show/1") and not a.sql("SELECT 1 FROM comments WHERE text LIKE '%FROGS%'")


def test_lies_are_not_believed(servers, ann, bob, eve):
    a, b, c = servers
    true = ann.booru("true")
    ann.upload("true", "honest")
    bob.get(f"/b/{true}")
    bob.follow(true)
    wait_for(lambda: b.post(true, 1), "the post")
    note = httpx.get(f"{a.base}/b/true/1", headers=AP).json()
    post_id, booru_id, inbox = note["id"], f"{a.base}/b/true", f"{b.base}/inbox"
    note["booruTags"] = [{"name": "lie"}]
    fake = eve.booru("fake")
    fake_id = f"{c.base}/b/fake"
    bob.get(f"/b/{fake}")
    bob.follow(fake)

    def update(actor, **more):
        return {"id": f"{c.base}/activities/{time.monotonic_ns()}", "type": "Announce", "actor": actor,
                "object": {"type": "Update", "actor": actor, "object": {**note, **more}}}
    assert signed(fake_id, c, update(booru_id), inbox) == 403                   # in another booru's name
    signed(fake_id, c, update(fake_id), inbox)                                  # about another booru's post
    signed(fake_id, c, update(fake_id, audience=fake_id), inbox)
    signed(fake_id, c, {"id": f"{c.base}/activities/x", "type": "Announce", "actor": fake_id,
                        "object": {"type": "Delete", "actor": fake_id, "object": post_id}}, inbox)
    signed(eve.id, c, {"id": f"{c.base}/activities/y", "type": "Delete", "actor": eve.id, "object": post_id}, f"{a.base}/inbox")
    signed(eve.id, c, {"id": f"{c.base}/activities/z", "type": "Create", "actor": eve.id, "object": {
        "id": f"{b.base}/comment/forged", "type": "Note", "attributedTo": bob.id, "inReplyTo": post_id, "to": [PUBLIC],
        "content": "forged"}}, f"{a.base}/inbox")
    # A comment that the fake booru says came from bob's server.
    signed(fake_id, c, {"id": f"{c.base}/activities/w", "type": "Announce", "actor": fake_id, "object": {
        "type": "Create", "object": {"id": f"{a.base}/comment/forged", "type": "Note", "attributedTo": ann.id, "inReplyTo": post_id,
                                     "content": "forged"}}}, inbox)
    # A change of tags in someone else's name, and a picture that isn't what was described.
    offer = {"id": f"{b.base}/proposal/forged", "type": "Offer", "actor": eve.id, "target": booru_id,
             "object": {"type": "BooruTagChange", "post": post_id, "addTags": [{"name": "lie"}]}}
    assert signed(eve.id, c, offer, f"{a.base}/inbox") == 400
    signed(eve.id, c, {**offer, "id": f"{c.base}/proposal/wrong", "object": {
        "type": "BooruUpload", "url": f"{c.base}/static/icon.svg", "sha256": "0" * 64, "rating": "safe"}}, f"{a.base}/inbox")
    wait_for(lambda: a.sql("SELECT 1 FROM proposals WHERE status='refused' AND ap_id LIKE '%/wrong'"), "the refusal")
    body = json.dumps(offer).encode()
    assert httpx.post(f"{a.base}/inbox", content=body, headers={"Signature": "x"}).status_code == 401
    assert b.post(true, 1)["tags"] == a.post("true", 1)["tags"] == {"honest": "general"}
    assert b.post(true, 1)["status"] == a.post("true", 1)["status"] == "live"
    assert not a.sql("SELECT 1 FROM comments WHERE text='forged'") and not b.sql("SELECT 1 FROM comments WHERE text='forged'")


def test_an_offer_sent_twice_is_done_once(servers, ann, eve):
    a, _, c = servers
    ann.booru("once")
    ann.upload("once", "x")
    offer = {"id": f"{c.base}/proposal/twice", "type": "Offer", "actor": eve.id, "target": f"{a.base}/b/once",
             "object": {"type": "BooruTagChange", "post": f"{a.base}/b/once/1", "addTags": [{"name": "y"}], "removeTags": []}}
    for _ in range(2):
        assert signed(eve.id, c, offer, f"{a.base}/inbox") == 202
    assert len(a.sql("SELECT t.id FROM tag_changes t JOIN posts p ON p.id=t.post_id JOIN boorus b ON b.id=p.booru_id WHERE b.name='once'")) == 2


def test_blocking_a_server(servers, ann, eve):
    a, _, c = servers
    ann.booru("shut")
    ann.upload("shut", "x")
    signed(eve.id, c, {"id": f"{c.base}/likes/9", "type": "Like", "actor": eve.id, "object": f"{a.base}/b/shut/1"}, f"{a.base}/inbox")
    assert a.post("shut", 1)["fav_count"] == 1
    # Every server here has the same host, so this blocks them all. It comes last.
    ann.post("/admin/server", domain="127.0.0.1", action="block")
    assert signed(eve.id, c, {"id": f"{c.base}/undo/9", "type": "Undo", "actor": eve.id, "object": {
        "id": f"{c.base}/likes/9", "type": "Like", "object": f"{a.base}/b/shut/1"}}, f"{a.base}/inbox") == 403
    ann.get(f"/b/whatever@{c.domain}", 403)
    ann.post("/admin/server", domain="127.0.0.1", action="unblock")


def test_votes_travel(servers, ann, bob, eve):
    """Bob on b votes on a post in a booru on a; a counts it, and so does b's copy at once. Lemmy's Dislike is a down vote."""
    a, b, c = servers
    vote = ann.booru("vote")
    ann.upload("vote", "cat")
    there = f"vote@{a.domain}"
    bob.get(f"/b/{there}/1")
    assert bob.post(f"/b/{there}/1/vote", value="1").status_code == 303
    assert b.post(there, 1)["score"] == 1                                    # the copy, at once
    wait_for(lambda: a.post("vote", 1)["score"] == 1, "bob's up vote on a")
    bob.post(f"/b/{there}/1/vote", value="-1")
    wait_for(lambda: a.post("vote", 1)["down_votes"] == 1 and a.post("vote", 1)["up_votes"] == 0, "the change to down")
    assert 'aria-pressed="true" title="Vote down"' in bob.get(f"/b/{there}/1")
    bob.post(f"/b/{there}/1/vote", value="0")
    wait_for(lambda: a.post("vote", 1)["score"] == 0, "taking it back")

    note = f"{a.base}/b/vote/1"                                              # as Lemmy does it
    dislike = {"id": f"{c.base}/dislikes/1", "type": "Dislike", "actor": eve.id, "object": note}
    assert signed(eve.id, c, dislike, f"{a.base}/inbox") == 202
    assert a.post("vote", 1)["score"] == -1
    signed(eve.id, c, {"id": f"{c.base}/undo/1", "type": "Undo", "actor": eve.id, "object": dislike}, f"{a.base}/inbox")
    assert a.post("vote", 1)["score"] == 0
    old = {"id": f"{c.base}/votes/1", "type": "BooruVote", "actor": eve.id, "object": note, "vote": 1, "published": "2026-12-22T10:00:00Z"}
    signed(eve.id, c, {**old, "id": f"{c.base}/votes/2", "vote": -1, "published": "2026-12-22T11:00:00Z"}, f"{a.base}/inbox")
    signed(eve.id, c, old, f"{a.base}/inbox")                               # arrives late: the newer vote stands
    assert a.post("vote", 1)["score"] == -1
    assert signed(eve.id, c, {**old, "id": f"{c.base}/votes/3", "vote": 7}, f"{a.base}/inbox") == 400

    ann.post("/b/vote/settings", title="Vote", max_rating="safe", upload_policy="anyone", comment_policy="anyone",
             listed="true")                                                  # without remoteVotes
    note_json = httpx.get(f"{a.base}/b/vote", headers=AP).json()
    assert note_json["remoteVotes"] is False
    signed(eve.id, c, {**old, "id": f"{c.base}/votes/4", "vote": 1, "published": "2026-12-22T12:00:00Z"}, f"{a.base}/inbox")
    assert a.post("vote", 1)["score"] == -1                                  # not counted
    ann.post("/b/vote/1/vote", value="1")                                    # but votes from a still are
    assert a.post("vote", 1)["score"] == 0


def test_votes_on_comments_travel(servers, ann, bob, eve):
    a, b, c = servers
    ann.booru("cvote")
    ann.upload("cvote", "cat")
    there = f"cvote@{a.domain}"
    bob.post(f"/b/{there}/follow", action="follow")
    wait_for(lambda: a.sql("SELECT 1 FROM follows f JOIN boorus b ON b.id=f.booru_id WHERE b.name='cvote' AND f.user_id IN "
                           "(SELECT id FROM users WHERE NOT local)"), "bob's follow")
    bob.get(f"/b/{there}/1")
    ann.post("/b/cvote/1/comment", text="Vote on me")
    row = lambda server: server.sql("SELECT * FROM comments WHERE text='Vote on me'")
    wait_for(lambda: row(b), "ann's comment on b")
    here, copy = row(a)[0], row(b)[0]
    assert bob.post(f"/b/{there}/1/comments/{copy['id']}/vote", value="1").status_code == 303
    assert row(b)[0]["up_votes"] == 1                                        # the copy, at once
    wait_for(lambda: row(a)[0]["up_votes"] == 1, "bob's vote on a")
    like = {"id": f"{c.base}/likes/c1", "type": "Like", "actor": eve.id, "object": here["ap_id"]}
    signed(eve.id, c, like, f"{a.base}/inbox")                               # Lemmy's up vote
    assert row(a)[0]["up_votes"] == 2
    note = httpx.get(f"{a.base}/b/cvote/1", headers=AP).json()
    assert note["commentVotes"] == [{"id": here["ap_id"], "upVotes": 2, "downVotes": 0}]
    b.sql("UPDATE posts SET fetched_at='2020-01-01 00:00:00.000000'")
    b.sql("UPDATE boorus SET synced_at='2020-01-01 00:00:00.000000'")
    bob.get(f"/b/{there}/1")
    wait_for(lambda: row(b)[0]["up_votes"] == 2, "the score on b")
    signed(eve.id, c, {"id": f"{c.base}/undo/c1", "type": "Undo", "actor": eve.id, "object": like}, f"{a.base}/inbox")
    assert row(a)[0]["up_votes"] == 1
    signed(eve.id, c, {"id": f"{c.base}/dislikes/c1", "type": "Dislike", "actor": eve.id, "object": here["ap_id"]}, f"{a.base}/inbox")
    assert row(a)[0]["down_votes"] == 1


def test_direct_messages_travel(servers, ann, bob, eve):
    a, b, c = servers
    assert ann.post(f"/messages/bob@{b.domain}", text="Hello from a").status_code == 303
    wait_for(lambda: "Hello from a" in bob.get(f"/messages/ann@{a.domain}"), "ann's message on b")
    assert "Hello from a" not in bob.get(f"/u/ann@{a.domain}") and not b.sql("SELECT 1 FROM comments WHERE text LIKE 'Hello%'")
    bob.post(f"/messages/ann@{a.domain}", text="Hi ann")
    wait_for(lambda: "Hi ann" in ann.get(f"/messages/bob@{b.domain}"), "bob's answer on a")
    first = a.sql("SELECT ap_id FROM messages WHERE text='Hello from a'")[0]["ap_id"]
    assert b.sql("SELECT in_reply_to FROM messages WHERE text='Hi ann'")[0]["in_reply_to"] == first

    # As Mastodon sends a private mention: a mention at the start, and addressed only to ann.
    note = {"id": f"{c.base}/statuses/dm1", "type": "Note", "attributedTo": eve.id, "to": [ann.id], "cc": [],
            "content": f'<p><span class="h-card"><a href="{ann.id}">@<span>ann</span></a></span> psst, <b>secret</b></p>',
            "tag": [{"type": "Mention", "href": ann.id}]}
    assert signed(eve.id, c, {"id": f"{c.base}/activities/dm1", "type": "Create", "actor": eve.id, "to": [ann.id], "object": note},
                  f"{a.base}/inbox") == 202
    text = a.sql("SELECT text FROM messages WHERE ap_id=?", note["id"])[0]["text"]
    assert text == "psst, secret"
    signed(eve.id, c, {"id": f"{c.base}/activities/dm2", "type": "Delete", "actor": eve.id, "object": note["id"]}, f"{a.base}/inbox")
    assert not a.sql("SELECT 1 FROM messages WHERE ap_id=?", note["id"])

    # Taking one back asks the other server to delete it too.
    mine = a.sql("SELECT id FROM messages WHERE text='Hello from a'")[0]["id"]
    ann.post(f"/messages/m/{mine}", action="unsend")
    wait_for(lambda: not b.sql("SELECT 1 FROM messages WHERE text='Hello from a'"), "the message gone from b")

    # Who may write: bob takes messages only from people on his own server, except those he wrote to first.
    bob.post("/messages/settings", messages_from="local")
    eve.post(f"/messages/bob@{b.domain}", text="Can you hear me?")
    time.sleep(1.5)
    assert not b.sql("SELECT 1 FROM messages WHERE text='Can you hear me?'")
    bob.post("/messages/settings", messages_from="everyone")


def test_profiles_travel(servers, ann, bob):
    a, b, _ = servers
    ann.post("/settings/page/links", label=["Art", "Pronouns"], value=["https://example.com/ann", "she/her"])
    ann.post("/settings/page/pictures", files={"avatar": ("a.png", picture(), "image/png")})
    actor = httpx.get(ann.id, headers=AP).json()
    assert actor["icon"]["url"].startswith(a.base + "/logo/")
    assert [p["name"] for p in actor["attachment"]] == ["Art", "Pronouns"] and 'rel="me' in actor["attachment"][0]["value"]
    b.sql("UPDATE users SET fetched_at=NULL WHERE ap_id=?", ann.id)
    bob.get(f"/messages/ann@{a.domain}")                                 # opening it fetches her again
    wait_for(lambda: b.sql("SELECT avatar FROM users WHERE ap_id=?", ann.id)[0]["avatar"], "her picture's address on b")
    assert "she/her" in bob.get(f"/u/ann@{a.domain}")
