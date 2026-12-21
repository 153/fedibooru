"""python -m fedibooru <command>"""

from __future__ import annotations

import argparse
import os
import secrets
import sys

from .config import RATINGS, settings


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="fedibooru", description="A booru server that federates over ActivityPub.")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="run the server")
    serve.add_argument("--host", default=settings.host)
    serve.add_argument("--port", type=int, default=settings.port)
    commands.add_parser("make-admin", help="make someone an admin").add_argument("username")
    commands.add_parser("reset-password", help="give someone a new password").add_argument("username")
    shimmie = commands.add_parser("import-shimmie", help="add the posts of a Shimmie2 booru to a booru here",
                                  description="Adds what tools/shimmie-export.php packed. Running it again only adds what's missing.")
    shimmie.add_argument("file", help="shimmie.tar")
    shimmie.add_argument("booru", help="the short name of the booru here. Start it on the website first")
    shimmie.add_argument("--as", dest="uploader", required=True, metavar="NAME", help="the account here that the posts will belong to")
    shimmie.add_argument("--user", action="append", default=[], metavar="OLD=NEW",
                         help="give OLD's posts and comments to the account NEW here. Can be repeated")
    shimmie.add_argument("--unrated", choices=RATINGS, default="", help="the rating for posts without one. Otherwise they're skipped")
    shimmie.add_argument("--check", action="store_true", help="only say what would happen")
    commands.add_parser("look-alikes", help="fingerprint pictures that have none yet, and find those that look alike",
                        description="New uploads are done as they come. Run this once after upgrading, and after an import.") \
        .add_argument("booru", nargs="?", help="only this booru (its short name). Otherwise every booru here")
    args = parser.parse_args(argv)

    if args.command == "serve":
        import uvicorn
        uvicorn.run("fedibooru.app:app", host=args.host, port=args.port, proxy_headers=settings.proxy_headers,
                    forwarded_allow_ips="127.0.0.1" if settings.proxy_headers else None)
        return

    if hasattr(os, "geteuid") and os.path.exists(settings.db) and os.stat(settings.db).st_uid != os.geteuid():
        import pwd
        name = pwd.getpwuid(os.stat(settings.db).st_uid).pw_name
        sys.exit(f"Run this as {name}, or the server can't change what it writes: sudo -u {name} {sys.executable} -m fedibooru …")

    from . import accounts
    from .db import SessionLocal, init_db
    init_db()
    if args.command == "import-shimmie":
        return _import_shimmie(args)
    if args.command == "look-alikes":
        return _look_alikes(args)
    with SessionLocal() as db:
        user = accounts.find_local(db, args.username)
        if user is None or user.deleted or user.is_bot:
            sys.exit(f"There's no account called {args.username} on this server.")
        if args.command == "make-admin":
            user.is_admin = True
            db.commit()
            print(f"@{user.username} is an admin now.")
        else:
            password = secrets.token_urlsafe(9)
            accounts.set_password(db, user, password)
            print(f"@{user.username}'s new password is: {password}\nThey should change it in Settings.")


def _import_shimmie(args) -> None:
    from . import accounts, boorus, shimmie
    from .db import SessionLocal
    from .errors import ServiceError

    with SessionLocal() as db:
        boorus.load_admin_settings(db)                  # as the running server has it
        def account(name: str):
            user = accounts.find_local(db, name)
            if user is None or user.deleted or user.is_bot:
                sys.exit(f"There's no account called {name} on this server.")
            return user

        booru = boorus.find(db, args.booru)
        if booru is None or not booru.local or booru.deleted:
            sys.exit(f"There's no booru called {args.booru} on this server. Start it on the website first.")
        if bad := [pair for pair in args.user if not all(pair.partition("="))]:
            sys.exit(f"Write --user OLD=NEW, not {bad[0]}.")
        uploader = account(args.uploader)
        mine, address = uploader.username, booru.address
        people = {old: account(new) for old, _, new in (pair.partition("=") for pair in args.user)}

        def progress(n: int, total: int) -> None:
            if n % 20 == 0:
                print(f"\r{n} of {total}", end="", file=sys.stderr, flush=True)
        try:
            r = shimmie.run(db, args.file, booru, uploader, people, args.unrated, args.check, progress)
        except ServiceError as e:
            sys.exit(e.message)

    def many(n: int, thing: str) -> str:
        return f"{n} {thing}{'' if n == 1 else 's'}"

    print("\r", end="", file=sys.stderr)
    for problem in r.problems:
        print(problem)
    would = "would be " if args.check else ""
    if r.aliases:
        print(f"{r.aliases} tag {'alias' if r.aliases == 1 else 'aliases'} {would}added.")
    if r.implications:
        print(f"{r.implications} auto {'tag' if r.implications == 1 else 'tags'} {would}added, as implications.")
    for problem in r.aliases_skipped[:20]:
        print(f"Left out: {problem}")
    print(f"{many(r.added, 'post')} {would}added to {address}, {'with' if r.kept_numbers else 'without'} their numbers from Shimmie.")
    if r.already:
        print(f"{r.already} {'was' if r.already == 1 else 'were'} here already.")
    for why, n in r.skipped.most_common():
        print(f"{n} skipped: {why}.")
    if "not rated" in r.skipped:
        print("  To add those too, run it again with --unrated safe (or questionable, or explicit).")
    if r.comments or r.comments_left:
        print(f"{many(r.comments, 'comment')} {would}added."
              + (f" {r.comments_left} left out, because their authors aren't named with --user." if r.comments_left else ""))
    if r.names:
        print(f"Given to {mine}, because nobody was named for them with --user: "
              + ", ".join(f"{name} ({n})" for name, n in r.names.most_common(20)) + (", …" if len(r.names) > 20 else ""))
    out = r.left_out
    for n, why in ((out.get("hidden"), "in the trash, private or not approved"), (out.get("missing"), "without a file"),
                   *((n, f"of the kind .{ext}") for ext, n in (out.get("other") or {}).items())):
        if n:
            print(f"The export itself left out {n} {why}.")
    if not r.complete:
        sys.exit("THE FILE ISN'T COMPLETE. Export or copy it again, then run this again: it adds what's missing.")


def _look_alikes(args) -> None:
    from sqlalchemy import select
    from . import alike
    from .db import SessionLocal
    from .models import Booru
    with SessionLocal() as db:
        query = select(Booru).where(Booru.local, Booru.deleted.is_(False)).order_by(Booru.name)
        if args.booru:
            query = query.where(Booru.name == args.booru.lower().lstrip("!"))
        found = db.scalars(query).all()
        if not found:
            sys.exit(f"There's no booru called {args.booru} here." if args.booru else "There are no boorus here yet.")
        for booru in found:
            print(f"!{booru.name}…")
            done, pairs = alike.catch_up(db, booru)
            print(f"  {done} fingerprinted, {pairs} {'pair' if pairs == 1 else 'pairs'} that look alike.")
