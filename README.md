# Fedibooru

A server for boorus, picture boards where everything is found by its tags, that are part of the Fediverse. Any member can
start one. People on other Fedibooru servers can follow it, upload to it, tag and comment with the account they already
have. People on Mastodon should be able to follow it and reply, but that hasn't been tried with a real Mastodon server.

It's new, and hasn't run on a public server yet. The flagship will be at [fedibooru.net](https://fedibooru.net).
[DESIGN.md](DESIGN.md) says what's planned, and [PROTOCOL.md](PROTOCOL.md) how servers talk to each other.

## Try it

You need Python 3.11 or newer. On Linux and macOS, write `.venv/bin` for `.venv/Scripts`.

```
python -m venv .venv
.venv/Scripts/python -m pip install -e .[dev]
.venv/Scripts/python -m fedibooru serve
```

Open http://localhost:8000 and sign up. The first account is the admin.

## Run it for others

1. Copy `config.example.toml` to `config.toml`. Set `base_url` to your `https://` address, and `secret`, `contact` and
   `proxy_headers`.
2. Put a web server that does HTTPS, such as Caddy or nginx, in front of it.
3. Back up the database and the `files` folder together.

**The address can't change** once other servers have seen yours.

You'll be hosting pictures from strangers. Look up your duties first: takedown notices, age checks and reporting illegal
material differ by country. Only posts rated safe are allowed until an admin raises the highest rating on the admin page.

Commands: `python -m fedibooru make-admin NAME` and `python -m fedibooru reset-password NAME`.

After upgrading from a version before look-alikes, run `python -m fedibooru look-alikes` once: it fingerprints the
pictures already posted, so moderators can find copies among them. New uploads are done as they come.

## Move from Shimmie2

1. Copy [tools/shimmie-export.php](tools/shimmie-export.php) into your old Shimmie's main folder and run it there. It only
   reads, and makes one file, `shimmie.tar`. Its first lines say how, also for hosts where you can't run commands.
2. On the Fedibooru website, start the booru that the posts should go to.
3. Put `shimmie.tar` on the Fedibooru server, and see what would happen:

   ```
   python -m fedibooru import-shimmie shimmie.tar BOORU --as YOURNAME --check
   ```

   Run it again without `--check` to do it. The site can stay open meanwhile.
   Then run `python -m fedibooru look-alikes BOORU` to find copies among what came.

Pictures, tags and their types, ratings, sources, titles and dates come along. Posts keep their numbers if the booru is
new. `--user OLD=NEW` gives someone's posts and comments to their account here, and can be repeated. Other posts go to
you, with the old name in their history. Posts without a rating are skipped unless you add, say, `--unrated safe`.

Tag aliases and auto tags (as implications) come along too. Accounts, favourites, pools, Flash and videos other than MP4 and WebM aren't imported, so keep a backup of your Shimmie.

## Change it

```
.venv/Scripts/python -m pytest
```

`tests/test_federation.py` starts three real servers and has them talk to each other, and lie to each other.

The code is in the public domain, under the [Unlicense](LICENSE). Please don't copy code in from Shimmie2 or other
boorus: their licences don't allow it.
