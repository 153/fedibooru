# Fedibooru

A server for boorus, picture boards where everything is found by its tags, that are part of the Fediverse. Any member can
start one. People on other Fedibooru servers can follow it, upload to it, tag and comment with the account they already
have. People on Mastodon should be able to follow it and reply, but that hasn't been tried with a real Mastodon server.

It's new, and hasn't run on a public server yet. [DESIGN.md](DESIGN.md) says what's planned, and
[PROTOCOL.md](PROTOCOL.md) how servers talk to each other.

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
material differ by country. Only posts rated safe are allowed until you raise `max_rating`.

Commands: `python -m fedibooru make-admin NAME` and `python -m fedibooru reset-password NAME`.

## Change it

```
.venv/Scripts/python -m pytest
```

`tests/test_federation.py` starts three real servers and has them talk to each other, and lie to each other.

The code is in the public domain, under the [Unlicense](LICENSE). Please don't copy code in from Shimmie2 or other
boorus: their licences don't allow it.
