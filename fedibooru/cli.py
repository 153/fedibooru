"""python -m fedibooru <command>"""

from __future__ import annotations

import argparse
import secrets
import sys

from .config import settings


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="fedibooru", description="A booru server that federates over ActivityPub.")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="run the server")
    serve.add_argument("--host", default=settings.host)
    serve.add_argument("--port", type=int, default=settings.port)
    commands.add_parser("make-admin", help="make someone an admin").add_argument("username")
    commands.add_parser("reset-password", help="give someone a new password").add_argument("username")
    args = parser.parse_args(argv)

    if args.command == "serve":
        import uvicorn
        uvicorn.run("fedibooru.app:app", host=args.host, port=args.port, proxy_headers=settings.proxy_headers,
                    forwarded_allow_ips="127.0.0.1" if settings.proxy_headers else None)
        return

    from . import accounts
    from .db import SessionLocal, init_db
    init_db()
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
