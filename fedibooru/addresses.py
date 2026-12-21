"""The network addresses people sign up and log in from, kept for a while to catch one person making many accounts.

Only for accounts here, and only the address of signing up and of the last login. They're shown to admins and nobody
else, never written to the public moderation log, and forgotten after keep_addresses_days (0: none are kept at all).
Deleting an account forgets them at once.

People who share a network, such as a household, a school or a phone company's customers, look alike here, so a
shared network is a reason to look closer, not proof. A network is an IPv4 /24 or an IPv6 /64.

Admins can stop sign-ups from a network. Someone with an invite can still join from it.
"""

from __future__ import annotations

import ipaddress
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .config import settings
from .errors import ServiceError
from .models import BlockedNetwork, User, utcnow


def network(address: str | None) -> str | None:
    """The network an address is in, written like 203.0.113.0/24."""
    try:
        ip = ipaddress.ip_address((address or "").strip())
    except ValueError:
        return None
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return str(ipaddress.ip_network(f"{ip}/{24 if ip.version == 4 else 64}", strict=False))


def keeping() -> bool:
    return settings.keep_addresses_days > 0


def signed_up(db: Session, user: User, address: str) -> None:
    """The caller commits."""
    if keeping() and network(address):
        user.signup_address = user.last_address = address
        user.address_seen_at = utcnow()


def logged_in(db: Session, user: User, address: str) -> None:
    if keeping() and network(address):
        user.last_address, user.address_seen_at = address, utcnow()
        db.commit()


def forget_old(db: Session) -> None:
    """Forget addresses older than keep_addresses_days, or all of them if none are to be kept."""
    cutoff = utcnow() - timedelta(days=settings.keep_addresses_days)
    db.execute(update(User).where(User.signup_address.is_not(None), User.created_at < cutoff).values(signup_address=None))
    db.execute(update(User).where(User.last_address.is_not(None), User.address_seen_at < cutoff)
               .values(last_address=None, address_seen_at=None))
    db.commit()


def forget(user: User) -> None:
    user.signup_address = user.last_address = user.address_seen_at = None


def networks_of(user: User) -> set[str]:
    return {n for n in (network(user.signup_address), network(user.last_address)) if n}


def neighbours(db: Session, people: list[User]) -> dict[int, list[User]]:
    """For each of `people`, the other accounts here whose kept addresses are in one of the same networks."""
    wanted = {p.id: networks_of(p) for p in people}
    if not any(wanted.values()):
        return {}
    everyone = db.scalars(select(User).where(User.local, User.deleted.is_(False),
                                             (User.signup_address.is_not(None)) | (User.last_address.is_not(None))))
    by_network: dict[str, list[User]] = {}
    for other in everyone:
        for n in networks_of(other):
            by_network.setdefault(n, []).append(other)
    return {pid: sorted({o.id: o for n in nets for o in by_network.get(n, []) if o.id != pid}.values(), key=lambda o: -o.id)
            for pid, nets in wanted.items() if nets}


def on_network(db: Session, net: str) -> list[User]:
    return [u for u in db.scalars(select(User).where(User.local, User.deleted.is_(False),
                                                     (User.signup_address.is_not(None)) | (User.last_address.is_not(None)))
                                  .order_by(User.id.desc()))
            if net in networks_of(u)]


# ---- blocked networks ------------------------------------------------------------------------------------------


def parse_range(text: str) -> str:
    """An address or a range, as a network. A single address stands for its /24 or /64."""
    text = text.strip()
    try:
        if "/" in text:
            net = ipaddress.ip_network(text, strict=False)
            if net.prefixlen < (8 if net.version == 4 else 32):
                raise ServiceError("That range is too wide.")
            return str(net)
    except ValueError:
        raise ServiceError("Give an address, like 203.0.113.7, or a range, like 203.0.113.0/24.") from None
    found = network(text)
    if found is None:
        raise ServiceError("Give an address, like 203.0.113.7, or a range, like 203.0.113.0/24.")
    return found


def is_blocked(db: Session, address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    now = utcnow()
    for row in db.scalars(select(BlockedNetwork)):
        if row.until is not None and row.until <= now:
            continue
        net = ipaddress.ip_network(row.network)
        if net.version == ip.version and ip in net:
            return True
    return False


def block(db: Session, admin: User, text: str, note: str = "", days: int = 0) -> BlockedNetwork:
    from .boorus import log
    if not admin.is_admin:
        raise ServiceError("Only admins can do that.", 403)
    if not 0 <= days <= 3650:
        raise ServiceError("Give a number of days up to 3,650, or 0 for no end.")
    net = parse_range(text)
    row = db.get(BlockedNetwork, net) or BlockedNetwork(network=net)
    row.note, row.until = note.strip()[:300], utcnow() + timedelta(days=days) if days else None
    db.add(row)
    log(db, None, admin, "stopped sign-ups from a network" + (f" for {days} day{'s' if days != 1 else ''}" if days else ""))
    db.commit()                                     # the log says which network to nobody: it's about people
    return row


def unblock(db: Session, admin: User, net: str) -> None:
    from .boorus import log
    if not admin.is_admin:
        raise ServiceError("Only admins can do that.", 403)
    row = db.get(BlockedNetwork, net)
    if row is not None:
        db.delete(row)
        log(db, None, admin, "let a network sign up again")
        db.commit()


def blocked(db: Session) -> list[tuple[BlockedNetwork, int]]:
    """Each blocked network, with how many accounts here have a kept address in it."""
    rows = list(db.scalars(select(BlockedNetwork).order_by(BlockedNetwork.created_at.desc())))
    return [(r, len(on_network(db, r.network)) if "/" in r.network and r.network.endswith(("/24", "/64")) else 0) for r in rows]
