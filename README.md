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
Admins can also reset a password on the website, from someone's page or the admin page, but not another admin's.

After upgrading from a version before look-alikes, run `python -m fedibooru look-alikes` once: it fingerprints the
pictures already posted, so moderators can find copies among them. New uploads are done as they come.

### Subdomains

Boorus can also be at their own subdomain, so that `https://cats.example.com/12` shows `https://example.com/b/cats/12`.
Browsers that open the long address are sent to the subdomain. `!cats@example.com` and everything other servers see stay
the same.

1. Add a DNS record for `*.example.com` that leads to your server.
2. Get a certificate for `*.example.com`. With Let's Encrypt, that means proving you control the domain's DNS: certbot has
   plugins for many DNS companies, which also renew it.
3. Have your web server pass those addresses on like the main one, with the `Host` header unchanged. With nginx:

   ```
   server {
       listen 443 ssl;
       listen [::]:443 ssl;
       server_name *.example.com;
       ssl_certificate /etc/letsencrypt/live/YOUR-CERTIFICATE/fullchain.pem;
       ssl_certificate_key /etc/letsencrypt/live/YOUR-CERTIFICATE/privkey.pem;
       client_max_body_size 25m;

       location / {
           proxy_pass http://127.0.0.1:8000;
           proxy_set_header Host $host;
           proxy_set_header X-Forwarded-For $remote_addr;
           proxy_set_header X-Forwarded-Proto $scheme;
       }
   }
   ```

4. Set `subdomains = true` in `config.toml` and restart. Everyone has to log in again, once.

One login counts at every subdomain, so don't let others run a website of their own on one. A `_` in a booru's name
becomes `-`. To try it on your own computer, use `base_url = "http://booru.localhost:8000"`.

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
