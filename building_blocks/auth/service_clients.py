"""Service clients: how they sign in, how often they may call, and how they change (issue 0090, ADR-046).

- **Secrets.** A secret is 43 URL-safe characters (secrets.token_urlsafe(32)), shown once when it is
  made. Only its pbkdf2_sha256 hash is stored, and Django's hasher compares in constant time.
- **Signing in.** authenticate(name, secret, ident=...) returns the active client or raises
  InvalidCredentials. An unknown or disabled name is checked against a dummy hash, so it costs as
  much as a wrong secret. During a rotation the previous secret also works, until
  previous_valid_until.
- **A secret is hashed once per process.** A pbkdf2 check costs about 0.1 s, too much for every
  call of a client that calls hundreds of times a minute. Once a secret has matched a stored hash,
  the process keeps an HMAC of it under a key that exists only in its memory, and later calls
  compare against that in constant time. The row is still read on every call, so disabling the
  client or ending a rotation takes effect at once: a remembered secret counts only while the
  hash it matched is one the row still accepts.
- **Failed sign-ins are limited per caller** (``ident``, the caller's address as DRF's throttles
  see it): after MAX_FAILURES in a minute the caller gets TooManyAttempts before any hashing, so
  wrong secrets can't burn CPU. The limit is per caller, not per client name, so nobody can lock
  the real client out by sending wrong secrets for its name; a remembered secret skips it.
- **Quota.** spend() counts a client's calls in the current minute; past its quota_per_minute it
  raises QuotaExceeded.
- **The counters** are fixed one-minute windows on the state alias. When that is down they fall
  back to a counter in this process, which is coarser (each process counts alone) but never fails
  open (docs/architecture/08-auth-and-permissions.md).
- **Changes** (create_client, rotate_secret, disable_client) are commands. Each logs the operator
  and the reason, never a secret. audit_event (ADR-032) doesn't exist yet: the log line stands in.
"""

import hashlib
import hmac
import logging
import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import timedelta
from functools import lru_cache

from django.contrib.auth.hashers import check_password, make_password

from building_blocks import clock
from building_blocks.cache import state
from building_blocks.ids import uuid7_str
from building_blocks.persistence.command import command

logger = logging.getLogger(__name__)

OWNER = "building_blocks"
HASHER = "pbkdf2_sha256"
# What a client may be allowed to do for someone else. discord_member: act as the member whose
# Discord id the request names (X-Act-As-Discord-Id).
DISCORD_MEMBER = "discord_member"
CAPABILITIES = frozenset({DISCORD_MEMBER})
NAME = re.compile(r"[a-z][a-z0-9-]{0,63}")
# "<module>.<action>", such as contributions.write or integrations.heartbeat.
SCOPE = re.compile(r"[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*")
DISCORD_ID = re.compile(r"[0-9]{17,20}")
MAX_SECRET = 128
MAX_FAILURES = 10
WINDOW_SECONDS = 60
MAX_QUOTA = 100_000
MAX_GRACE_HOURS = 168
MAX_OPERATOR = 64
MAX_REASON = 255
# Secrets a process remembers: one per client, two during a rotation.
MAX_REMEMBERED = 64


class InvalidCredentials(Exception):
    """No active client has this name and secret. Which part was wrong is never said."""


class TooManyAttempts(Exception):
    def __init__(self, wait: int):
        super().__init__(f"Too many failed sign-ins; try again in {wait} s.")
        self.wait = wait


class QuotaExceeded(Exception):
    def __init__(self, wait: int):
        super().__init__(f"Over quota; try again in {wait} s.")
        self.wait = wait


@dataclass(frozen=True)
class Issued:
    """A client and its new secret, to show once."""

    client_id: str
    name: str
    secret: str

    def __repr__(self) -> str:
        return f"Issued(client_id={self.client_id!r}, name={self.name!r}, secret=<hidden>)"


# ── counters ────────────────────────────────────────────────────────────────


class _LocalWindows:
    """Fixed one-minute counters in this process: the fallback while the state alias is down."""

    def __init__(self):
        self._counts: dict[str, int] = {}
        self._window = None
        self._lock = threading.Lock()

    def add(self, key: str, amount: int, window: int) -> int:
        with self._lock:
            if window != self._window:
                self._counts, self._window = {}, window
            if not amount:
                return self._counts.get(key, 0)  # a read adds no key
            self._counts[key] = self._counts.get(key, 0) + amount
            return self._counts[key]


_local = _LocalWindows()
_last_warning = float("-inf")


def _warn_state_down() -> None:
    global _last_warning
    now = time.monotonic()
    if now - _last_warning >= WINDOW_SECONDS:
        _last_warning = now
        logger.warning("service client counters: the state alias is down, counting in this process", exc_info=True)


def _count(key: str, amount: int) -> int:
    """Add ``amount`` (0 to only read) to this minute's counter ``key``; return its total.

    The total is the shared count plus what this process counted when it couldn't write to the
    state alias. So a state alias that answers reads but refuses writes (a full noeviction Redis)
    still sees every failure this process counted."""
    window = int(time.time() // WINDOW_SECONDS)
    full = f"svc:{key}:{window}"
    if amount:
        try:
            state.add(full, 0, WINDOW_SECONDS * 2)
            return int(state.incr(full, amount)) + _local.add(full, 0, window)
        except Exception:
            _warn_state_down()
            _local.add(full, amount, window)
    try:
        shared = int(state.get(full) or 0)
    except Exception:
        _warn_state_down()
        shared = 0
    return shared + _local.add(full, 0, window)


def _wait() -> int:
    """Seconds until the next window."""
    return max(1, WINDOW_SECONDS - int(time.time() % WINDOW_SECONDS))


# ── signing in ──────────────────────────────────────────────────────────────


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    return make_password(secrets.token_urlsafe(32), hasher=HASHER)


class _Remembered:
    """Secrets this process has verified, as HMACs under a key that never leaves its memory, by
    (client id, the stored hash the secret matched)."""

    def __init__(self):
        self._key = secrets.token_bytes(32)
        self._digests: OrderedDict[tuple[str, str], bytes] = OrderedDict()
        self._lock = threading.Lock()

    def _digest(self, secret: str) -> bytes:
        return hmac.new(self._key, secret.encode(), hashlib.sha256).digest()

    def add(self, client_id: str, matched_hash: str, secret: str) -> None:
        with self._lock:
            self._digests[(client_id, matched_hash)] = self._digest(secret)
            self._digests.move_to_end((client_id, matched_hash))
            while len(self._digests) > MAX_REMEMBERED:
                self._digests.popitem(last=False)

    def knows(self, client_id: str, accepted_hashes: list[str], secret: str) -> bool:
        digest = self._digest(secret)
        with self._lock:
            known = [self._digests.get((client_id, accepted)) for accepted in accepted_hashes]
        return any(entry is not None and hmac.compare_digest(entry, digest) for entry in known)

    def forget_all(self) -> None:
        with self._lock:
            self._digests.clear()


_remembered = _Remembered()


def _active_client(name, secret):
    """The active client named ``name``, or None; None too for a name or secret that can't be one."""
    from building_blocks.auth.models import ServiceClient

    if not isinstance(name, str) or not NAME.fullmatch(name):
        return None
    if not isinstance(secret, str) or not 0 < len(secret) <= MAX_SECRET:
        return None
    return ServiceClient.objects.filter(name=name, active=True).first()


def _accepted_hashes(client) -> list[str]:
    """The hashes a secret may match: the current one, and the previous one until its time is up."""
    accepted = [client.secret_hash]
    valid_until = client.previous_valid_until
    if client.previous_secret_hash and valid_until is not None and clock.now() < valid_until:
        accepted.append(client.previous_secret_hash)
    return accepted


def authenticate(name: str, secret: str, *, ident: str):
    """The active client with this name and secret. Raises InvalidCredentials, or TooManyAttempts
    after MAX_FAILURES failed sign-ins from ``ident`` this minute."""
    client = _active_client(name, secret)
    accepted = _accepted_hashes(client) if client is not None else []
    if client is not None and _remembered.knows(client.id, accepted, secret):
        return client
    # Hashed, so the key stays short: until NUM_PROXIES is set the address is the caller's own X-Forwarded-For.
    failures = f"auth-failures:{hashlib.sha256(str(ident).encode()).hexdigest()}"
    if _count(failures, 0) >= MAX_FAILURES:
        raise TooManyAttempts(_wait())
    if client is None:
        # The same work as a wrong secret, so a response's timing doesn't tell which names exist.
        check_password(secret if isinstance(secret, str) and len(secret) <= MAX_SECRET else "", _dummy_hash())
    else:
        for stored in accepted:
            if check_password(secret, stored):
                _remembered.add(client.id, stored, secret)
                return client
    _count(failures, 1)
    raise InvalidCredentials()


def spend(client_id: str, quota_per_minute: int) -> None:
    """Count one call by the client this minute; raise QuotaExceeded past its quota."""
    if _count(f"quota:{client_id}", 1) > quota_per_minute:
        raise QuotaExceeded(_wait())


def member_for_discord_id(discord_id: str) -> str | None:
    """The user id of the active member with this Discord id, or None."""
    from building_blocks.authz.models import UserRow

    if not DISCORD_ID.fullmatch(discord_id):
        return None
    return (
        UserRow.objects.filter(
            discord_id=discord_id, suspended_at__isnull=True, suspended_by__isnull=True, deleted_at__isnull=True
        )
        .values_list("id", flat=True)
        .first()
    )


# ── changes ─────────────────────────────────────────────────────────────────


def _text(value, what: str, limit: int) -> str:
    value = value.strip() if isinstance(value, str) else ""
    if not value or len(value) > limit:
        raise ValueError(f"A change names {what}, in 1 to {limit} characters.")
    return value


def _name(name) -> str:
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError(
            f"A client's name is lowercase letters, digits and hyphens, starting with a letter, at most 64: {name!r}."
        )
    return name


def _log(action: str, name: str, operator: str, reason: str) -> None:
    # The message carries everything, since LOG_FORMAT=text writes only the message.
    logger.info(
        "service client %s %s by %s: %s",
        name,
        action,
        operator,
        reason,
        extra={"service_client": name, "service_client_change": action, "operator": operator, "reason": reason},
    )


def create_client(name: str, *, scopes, act_as=(), quota_per_minute: int = 600, operator: str, reason: str) -> Issued:
    """Create an active client and return it with its secret, which is never stored or logged."""
    name = _name(name)
    scopes = sorted(set(scopes)) if not isinstance(scopes, str) else [scopes]
    if not scopes or not all(isinstance(scope, str) and SCOPE.fullmatch(scope) for scope in scopes):
        raise ValueError(f"A client has at least one scope, each '<module>.<action>': {scopes!r}.")
    act_as = sorted(set(act_as)) if not isinstance(act_as, str) else [act_as]
    unknown = [capability for capability in act_as if capability not in CAPABILITIES]
    if unknown:
        raise ValueError(f"Unknown act_as capability {unknown[0]!r}: one of {', '.join(sorted(CAPABILITIES))}.")
    if isinstance(quota_per_minute, bool) or not isinstance(quota_per_minute, int):
        raise ValueError(f"A quota is a whole number of calls a minute, not {quota_per_minute!r}.")
    if not 1 <= quota_per_minute <= MAX_QUOTA:
        raise ValueError(f"A quota is from 1 to {MAX_QUOTA} calls a minute, not {quota_per_minute}.")
    operator, reason = _text(operator, "who makes it", MAX_OPERATOR), _text(reason, "its reason", MAX_REASON)
    secret = secrets.token_urlsafe(32)
    client_id = _create(name, make_password(secret, hasher=HASHER), scopes, act_as, quota_per_minute)
    _log("created", name, operator, reason)
    return Issued(client_id, name, secret)


@command(OWNER)
def _create(name: str, secret_hash: str, scopes: list, act_as: list, quota_per_minute: int) -> str:
    from building_blocks.auth.models import ServiceClient

    if ServiceClient.objects.filter(name=name).exists():
        raise ValueError(f"A client named {name} already exists.")
    now = clock.now()
    client = ServiceClient.objects.create(
        id=uuid7_str(),
        name=name,
        secret_hash=secret_hash,
        scopes=scopes,
        act_as=act_as,
        quota_per_minute=quota_per_minute,
        active=True,
        created_at=now,
        updated_at=now,
    )
    return client.id


def rotate_secret(name: str, *, grace_hours: int = 24, operator: str, reason: str) -> Issued:
    """Give the client a new secret. The current one keeps working for ``grace_hours`` (0 ends it now)."""
    name = _name(name)
    if isinstance(grace_hours, bool) or not isinstance(grace_hours, int) or not 0 <= grace_hours <= MAX_GRACE_HOURS:
        raise ValueError(f"The grace period is from 0 to {MAX_GRACE_HOURS} whole hours, not {grace_hours!r}.")
    operator, reason = _text(operator, "who makes it", MAX_OPERATOR), _text(reason, "its reason", MAX_REASON)
    secret = secrets.token_urlsafe(32)
    client_id = _rotate(name, make_password(secret, hasher=HASHER), grace_hours)
    _log(f"rotated (the old secret works for {grace_hours} h)", name, operator, reason)
    return Issued(client_id, name, secret)


@command(OWNER)
def _rotate(name: str, secret_hash: str, grace_hours: int) -> str:
    from building_blocks.auth.models import ServiceClient

    client = ServiceClient.objects.select_for_update().filter(name=name).first()
    if client is None:
        raise LookupError(f"No client is named {name}.")
    now = clock.now()
    client.previous_secret_hash, client.previous_valid_until = client.secret_hash, now + timedelta(hours=grace_hours)
    client.secret_hash, client.updated_at = secret_hash, now
    client.save(update_fields=["previous_secret_hash", "previous_valid_until", "secret_hash", "updated_at"])
    return client.id


def disable_client(name: str, *, operator: str, reason: str) -> None:
    """Refuse the client's every secret from now on."""
    name = _name(name)
    operator, reason = _text(operator, "who makes it", MAX_OPERATOR), _text(reason, "its reason", MAX_REASON)
    _disable(name)
    _log("disabled", name, operator, reason)


@command(OWNER)
def _disable(name: str) -> None:
    from building_blocks.auth.models import ServiceClient

    if not ServiceClient.objects.filter(name=name).update(active=False, updated_at=clock.now()):
        raise LookupError(f"No client is named {name}.")
