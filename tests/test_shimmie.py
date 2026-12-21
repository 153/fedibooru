"""Importing what tools/shimmie-export.php makes. The file is built here by hand; the script itself needs PHP."""

import io
import json
import tarfile

import pytest
from sqlalchemy import select

from conftest import picture
from fedibooru import cli, shimmie
from fedibooru.db import SessionLocal
from fedibooru.models import Booru, Comment
from test_booru import Person, count, found, load


def pack(path, items, end=True, aliases=None, implications=None, **head):
    with tarfile.open(path, "w") as tar:
        def put(name, data):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        put("shimmie.json", json.dumps({"format": shimmie.FORMAT, "version": 1, "posts": len(items), **head}).encode())
        if aliases is not None:
            put("aliases.json", json.dumps(aliases).encode())
            put("implications.json", json.dumps(implications or []).encode())
        for about, data in items:
            put(f"posts/{about['id']}.json", json.dumps(about).encode())
            put(f"posts/{about['id']}.png", data)
        if end:
            put("end.json", json.dumps({"packed": len(items), "left_out": {"hidden": 1, "missing": 0, "other": {"swf": 2}}}).encode())
    return str(path)


def old(number, tags="cat", rating="s", **more):
    return {"id": number, "by": "Old Bob", "posted": f"2012-03-0{number % 9 + 1} 10:00:00", "rating": rating, "tags": tags.split(), **more}


@pytest.fixture
def ann():
    return Person()


def test_import(ann, tmp_path, capsys):
    bob, b = Person(), ann.booru()
    data = [picture() for _ in range(8)]
    items = [(old(5, "Cat artist:mei id:7 tagme", source="example.com/a", title="See >>9", locked=True,
                  comments=[{"by": "old bob", "posted": "2012-04-01 00:00:00+00", "text": "Nice"}, {"by": "x", "posted": "", "text": "Hm"}]), data[0]),
             (old(9, "dog", by="Someone <b>"), data[1]), (old(12, rating="?"), data[2]), (old(13, "loli"), data[3]),
             (old(14, rating="e"), data[4]), (old(20), b"broken"), (old(21, ""), data[5])]
    file = pack(tmp_path / "s.tar", items)
    run = ["import-shimmie", file, b, "--as", ann.name, "--user", f"OLD BOB={bob.name}"]
    cli.main([*run, "--check"])
    said = capsys.readouterr().out
    assert "4 posts would be added" in said and found(b, "") == []
    cli.main(run)
    said = capsys.readouterr().out
    assert "4 posts added" in said and "1 skipped: not rated" in said and "forbidden tag" in said and "Post 20:" in said
    assert "Someone <b> (1)" in said and "1 comment added. 1 left out" in said and "2 of the kind .swf" in said
    post, names = load(f"/b/{b}/5")
    assert names == ["mei", "cat", "id_7"] and post.uploader.username == bob.name and post.tags_locked
    assert post.source == "https://example.com/a" and f"{post.published_at:%Y-%m-%d}" == "2012-03-06"
    assert load(f"/b/{b}/9")[0].uploader.username == ann.name and load(f"/b/{b}/21")[1] == ["tagme"]
    assert found(b, "") == [5, 21, 9]
    ann.wants("explicit")
    assert found(b, "", ann.name) == [14, 5, 21, 9]
    assert count(b, "cat") == 2
    html = ann.get(f"/b/{b}/5")
    assert "Nice" in html and "Hm" not in html and f'href="/b/{b}/9"' in html
    assert "where it was post 9 by Someone &lt;b&gt;" in ann.get(f"/b/{b}/9/history")
    cli.main([*run, "--unrated", "safe"])                        # again: only what's missing
    said = capsys.readouterr().out
    assert "1 post added" in said and "4 were here already" in said and load(f"/b/{b}/12")[0].rating == "safe"
    assert ann.upload(b) == f"/b/{b}/22"
    with SessionLocal() as db:
        assert db.scalar(select(Booru.post_count).where(Booru.name == b)) == 6
        assert len(list(db.scalars(select(Comment).where(Comment.post_id == post.id)))) == 1


def test_into_a_booru_with_posts(ann, tmp_path, capsys):
    b = ann.booru(rating="safe")
    ann.upload(b)
    file = pack(tmp_path / "s.tar", [(old(1), picture()), (old(7), picture()), (old(8, rating="q"), picture())])
    cli.main(["import-shimmie", file, b, "--as", ann.name])
    said = capsys.readouterr().out
    assert "without their numbers" in said and "rated questionable" in said and sorted(found(b, "")) == [1, 2, 3]


def test_files_that_cant_be_used(ann, tmp_path, capsys):
    b = ann.booru()
    whole = pack(tmp_path / "s.tar", [(old(1), picture()), (old(2), picture())])
    cut = tmp_path / "cut.tar"
    cut.write_bytes(open(whole, "rb").read()[:3000])
    other = tmp_path / "x.tar"
    other.write_bytes(b"not a tar at all")
    for file, why in ((str(cut), "COMPLETE"), (str(other), "COMPLETE"), (pack(tmp_path / "e.tar", [], end=False), "COMPLETE"),
                      (pack(tmp_path / "f.tar", [], format="x"), "wasn't made"), (str(tmp_path / "none"), "no file")):
        with pytest.raises(SystemExit, match=why):
            cli.main(["import-shimmie", file, b, "--as", ann.name])
    for args, why in ((["nothing", "--as", ann.name], "no booru"), ([b, "--as", "nobody"], "no account"), ([b, "--as", ann.name, "--user", "x"], "OLD=NEW")):
        with pytest.raises(SystemExit, match=why):
            cli.main(["import-shimmie", whole, *args])


def test_import_aliases(ann, tmp_path, capsys):
    b = ann.booru()
    ann.upload(b, "kitty")                                   # imported before, with the old name
    items = [(old(7, "kitty artist:Mei_Chan"), picture()), (old(8, "meichan"), picture())]
    file = pack(tmp_path / "a.tar", items, aliases=[["kitty", "cat"], ["meichan", "mei_chan"], ["two words", "x"], ["a", "b c"]],
                implications=[["cat", "animal"], ["kitty", "pet"]])
    cli.main(["import-shimmie", file, b, "--as", ann.name, "--check"])
    assert "2 tag aliases would be added" in capsys.readouterr().out
    cli.main(["import-shimmie", file, b, "--as", ann.name])
    said = capsys.readouterr().out
    assert "2 tag aliases added" in said and "Left out: a → b c" in said and "2 auto tags added, as implications" in said
    assert set(found(b, "cat")) == set(found(b, "kitty")) == {1, 2} and set(found(b, "mei_chan")) == {2, 3}
    assert load(f"/b/{b}/2")[1] == ["mei_chan", "animal", "cat", "pet"]          # artist:Mei_Chan stayed an artist
    assert load(f"/b/{b}/1")[1] == ["animal", "cat", "pet"]       # kitty → pet came after kitty → cat: it's cat → pet
    cli.main(["import-shimmie", file, b, "--as", ann.name])
    said = capsys.readouterr().out
    assert "tag alias" not in said and "auto tag" not in said and "Left out: a → b c" in said
