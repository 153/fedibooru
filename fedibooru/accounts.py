"""Accounts on this server."""

from __future__ import annotations

import secrets
from datetime import timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import urls
from .config import RATINGS, settings
from .errors import ServiceError
from .models import Booru, Follow, KeyValue, Role, User, utcnow
from .security import generate_keypair, hash_password, valid_name, verify_password
from .tags import clean_name
from .text import clean_line, clean_text

BOT = "boorubot"      # uploads by people on other servers are credited to this account, for software that needs a local name
RESERVED = {"actor", "admin", "administrator", "inbox", "root", "support", "system", "new", "all", BOT}

# What programs that guess passwords try first, of those that are long enough.
COMMON = frozenset("""00000000 11111111 12121212 12341234 12344321 12345678 123456789 1234567890 12345678910 123123123 123321123
    147258369 1q2w3e4r 1q2w3e4r5t 1qaz2wsx 66666666 77777777 87654321 88888888 987654321 a1234567 a12345678 aa123456 abc12345
    abcd1234 abcdefgh admin123 admin1234 administrator asdfasdf asdfghjk asdfghjkl baseball changeme chocolate computer
    danbooru fediverse fedibooru football gelbooru hello123 iloveyou iloveyou1 internet letmein1 letmein123 michelle passw0rd
    p@ssw0rd p@ssword password password! password1 password12 password123 password1234 pokemon123 princess princess1 q1w2e3r4
    qwer1234 qwerty12 qwerty123 qwerty1234 qwertyui qwertyuiop sunshine superman starwars trustno1 welcome1 welcome123
    whatever zxcvbnm1 zxcvbnm123""".split())


def check_name_free(db: Session, name: str) -> None:
    """Users and boorus share one pool of names: WebFinger doesn't tell @name from !name.
    Deleted ones keep theirs, because other servers remember them."""
    if name in RESERVED:
        raise ServiceError(f"Nobody can use the name {name}, because it could be mistaken for the server itself. Pick another one.")
    if (db.scalar(select(User.id).where(User.local, User.username == name)) is not None
            or db.scalar(select(Booru.id).where(Booru.local, Booru.name == name)) is not None):
        raise ServiceError(f"The name {name} is taken.")


def _new_user(name: str, **values) -> User:
    private, public = generate_keypair()
    ap_id = urls.user(name)
    return User(username=name, domain=settings.domain, local=True, ap_id=ap_id, url=ap_id,
                inbox=f"{urls.base()}/ap/u/{name}/inbox", shared_inbox=urls.shared_inbox(),
                private_key_pem=private, public_key_pem=public, **values)


def _check_password(password: str, name: str = "") -> None:
    if len(password) < 8:
        raise ServiceError("The password needs at least 8 characters.")
    low = password.casefold()
    if low in COMMON or len(set(low)) < 3 or (name and len(low.replace(name, "")) < 4):
        raise ServiceError("That password is among the first that others would guess. Pick another one.")
    if len(password) > 1000:
        raise ServiceError("That password is too long.")


def register(db: Session, name: str, password: str, invite_id: int | None = None, address: str = "") -> User:
    name = name.strip().lower()
    if not valid_name(name):
        raise ServiceError("A username is 2 to 32 characters: a-z, 0-9 and _.")
    _check_password(password, name)
    check_name_free(db, name)
    first = not db.scalar(select(func.count()).select_from(User).where(User.local, User.is_bot.is_(False)))
    user = _new_user(name, is_admin=first, password_hash=hash_password(password))
    user.invite_id = invite_id
    from .addresses import signed_up
    signed_up(db, user, address)
    db.add(user)
    db.commit()
    return user


def bot(db: Session) -> User:
    user = db.scalar(select(User).where(User.local, User.username == BOT))
    if user is None:
        user = _new_user(BOT, display_name=f"{settings.name} bot", is_bot=True,
                         bio="Posts pictures that people on other servers added to boorus here. Each post says who it's from.")
        db.add(user)
        db.commit()
    return user


def instance_keys(db: Session) -> tuple[str, str]:
    """(private, public) key of the server itself, which signs its requests for things."""
    private, public = db.get(KeyValue, "private_key"), db.get(KeyValue, "public_key")
    if private is None or public is None:
        a, b = generate_keypair()
        db.add_all([KeyValue(key="private_key", value=a), KeyValue(key="public_key", value=b)])
        db.commit()
        return a, b
    return private.value, public.value


def log_in(db: Session, name: str, password: str) -> User | None:
    user = find_local(db, name)
    if user is None or user.deleted or not verify_password(password, user.password_hash):
        return None
    if user.suspended:
        raise ServiceError("This account is suspended" + (f" until {user.suspended_until:%Y-%m-%d %H:%M} UTC."
                                                           if user.suspended_until else "."), 403)
    return user


def set_password(db: Session, user: User, new: str) -> None:
    _check_password(new, user.username)
    user.password_hash = hash_password(new)
    user.session_version += 1      # logs out every other device
    db.commit()


def check_resettable(admin: User, who: User) -> None:
    if not admin.is_admin:
        raise ServiceError("Only admins can do that.", 403)
    if not who.local or who.is_bot or who.deleted:
        raise ServiceError("Only accounts on this server have a password here.")
    if who.id == admin.id:
        raise ServiceError("Change your own password in Settings.")
    if who.is_admin:                # or one admin could take over another's account
        raise ServiceError("Another admin's password can only be reset on the server itself, with the reset-password command.", 403)


def reset_password(db: Session, admin: User, who: User) -> str:
    """Give someone a new random password. It's in the public log, since whoever knows it could log in as them."""
    from . import boorus
    check_resettable(admin, who)
    password = secrets.token_urlsafe(9)
    boorus.log(db, None, admin, f"reset the password of {who.handle}")
    set_password(db, who, password)
    return password


def change_password(db: Session, user: User, old: str, new: str) -> None:
    if not verify_password(old, user.password_hash):
        raise ServiceError("The current password isn't right.")
    set_password(db, user, new)


def update_profile(db: Session, user: User, display_name: str, bio: str) -> None:
    from .boorus import check_links
    check_links(db, user, None, display_name, bio, before=f"{user.display_name or ''} {user.bio or ''}")
    from .filters import refuse
    refuse(db, user, None, display_name, bio, queue=False, before=f"{user.display_name or ''} {user.bio or ''}")
    user.display_name, user.bio = clean_line(display_name, 80) or None, clean_text(bio, 500)
    db.commit()


def choose_what_to_see(db: Session, user: User, rating: str, adult: bool, hidden_tags: str) -> None:
    if rating not in RATINGS or RATINGS.index(rating) > RATINGS.index(settings.max_rating):
        rating = "safe"
    if rating != "safe" and user.show_rating == "safe" and not adult:
        raise ServiceError("To see more than safe posts, confirm that you're an adult.")
    user.show_rating = rating
    user.hidden_tags = " ".join(dict.fromkeys(n for word in hidden_tags.split()[:500] if (n := clean_name(word))))
    db.commit()


def suspend(db: Session, admin: User, who: User, suspended: bool, days: int = 0) -> None:
    """`days`: how long, if it should end by itself; 0: until an admin lifts it."""
    from . import boorus
    if not admin.is_admin:
        raise ServiceError("Only admins can do that.", 403)
    if who.is_admin and who.local and suspended:
        raise ServiceError("An admin can't be suspended.")
    if not 0 <= days <= 3650:
        raise ServiceError("Give a number of days up to 3,650, or 0 for no end.")
    who.suspended = suspended
    who.suspended_until = utcnow() + timedelta(days=days) if suspended and days else None
    boorus.log(db, None, admin, f"suspended {who.handle}" + (f" for {days} day{'s' if days != 1 else ''}" if days else "")
               if suspended else f"lifted the suspension of {who.handle}")
    db.commit()


def delete_account(db: Session, user: User, password: str) -> None:
    """Their posts and comments stay, credited to "deleted user"."""
    from .ap import outbound
    if not verify_password(password, user.password_hash):
        raise ServiceError("The password isn't right.")
    if user.is_admin and not db.scalar(select(User.id).where(User.local, User.is_admin, User.id != user.id, User.deleted.is_(False))):
        raise ServiceError("You're the only admin. Make someone else an admin first.")
    outbound.announce_account_deletion(db, user)
    forget(db, user)
    user.password_hash, user.is_admin = None, False
    user.session_version += 1
    db.commit()
    outbound.wake()


def forget(db: Session, user: User) -> None:
    """Remove what we know about someone who deleted their account."""
    from . import posts
    user.deleted, user.display_name, user.bio, user.hidden_tags = True, None, "", ""
    from .addresses import forget as forget_addresses
    forget_addresses(user)
    posts.drop_favourites(db, user)
    db.execute(delete(Follow).where(Follow.user_id == user.id))
    db.execute(delete(Role).where(Role.user_id == user.id, Role.role != "banned"))
    from .models import Message, Notice, PersonBlock, SuggestionVote
    user.avatar = user.banner = None
    user.links = user.page_css = user.showcase = ""
    db.execute(delete(Message).where((Message.sender_id == user.id) | (Message.recipient_id == user.id), Message.reported.is_(None)))
    db.execute(delete(Notice).where(Notice.user_id == user.id))
    db.execute(delete(SuggestionVote).where(SuggestionVote.user_id == user.id))
    db.execute(delete(PersonBlock).where((PersonBlock.user_id == user.id) | (PersonBlock.blocked_id == user.id)))


def find_local(db: Session, name: str) -> User | None:
    return db.scalar(select(User).where(User.local, User.username == name.strip().lower().lstrip("@")))


def find_handle(db: Session, handle: str) -> User | None:
    """Someone this server already knows, by name or name@server."""
    name, _, domain = handle.strip().lstrip("@").partition("@")
    return db.scalar(select(User).where(func.lower(User.username) == name.lower(),
                                        User.domain == (domain.lower() or settings.domain)))
