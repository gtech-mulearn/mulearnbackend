"""Feature flags: declared in code, set in the database, read through a 30 s snapshot (issue 0074, ADR-031).

A module declares its flags in its own flags.py, which BuildingBlocksConfig.ready() imports
(discover()), so every declaration exists before the first request or task:

    # modules/contributions/flags.py
    from datetime import date

    from building_blocks import flags

    LEDGER_WRITES = flags.declare(
        "contributions.ledger_writes", kind="release", owner="contributions", expires=date(2027, 6, 30), default=False
    )

and reads it where the behaviour branches: ``flags.is_on(LEDGER_WRITES, user_id=user_id)``.

- **Declared.** Every flag has a kind, an owner, an expiry date and a default; a shadow flag also
  has a flip_by date. is_on() refuses a key nobody declared, so a typo fails loudly instead of
  reading off.
- **Set.** ``manage.py flag set <key> on|off|<percent> --reason "..." --by <who>`` writes the
  feature_flag row and a feature_flag_change row (the state before and after, who, why) in one
  transaction (set_flag()). A flag with no row is at its default.
- **Read.** is_on() reads a snapshot of every row, cached on the state alias for SNAPSHOT_SECONDS.
  A change clears the snapshot on commit, so it shows at once, or within 30 s if a process read
  the old rows just before.
- **Percent rollouts.** At N percent a flag is on for the users whose bucket(), a stable hash of
  "key:user_id" from 0 to 99, is below N: the same users at every call and in every process, and
  each flag picks its own users. Without a user id, a partial rollout reads off.
- **Store down.** When the snapshot can't be read (Redis or the database fails), is_on() returns
  the declared default and logs a warning, at most once a minute per process. **A flag that guards
  a write declares the default that doesn't write (fail closed).**
- **CI.** tests/architecture/test_flags.py fails once a release flag's expiry, or a shadow flag's
  flip_by date, has passed (overdue()).
"""

import hashlib
import logging
import re
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from types import MappingProxyType

from django.db import transaction
from django.utils.module_loading import autodiscover_modules

from building_blocks import clock
from building_blocks.cache import state
from building_blocks.persistence.command import command

logger = logging.getLogger(__name__)

OWNER = "building_blocks"
KINDS = ("release", "ops", "kill", "shadow", "experiment")
# Lowercase dot-separated segments, such as contributions.ledger_writes or schedule.org-aggregates.
KEY = re.compile(r"[a-z][a-z0-9_-]*(?:\.[a-z0-9][a-z0-9_-]*)*")
MAX_KEY = 100
MAX_OWNER = 64
MAX_ACTOR = 36
MAX_REASON = 255
SNAPSHOT_KEY = "flags:snapshot"
SNAPSHOT_SECONDS = 30
WARN_EVERY_SECONDS = 60.0


@dataclass(frozen=True)
class Flag:
    key: str
    kind: str
    owner: str
    expires: date
    default: bool
    flip_by: date | None = None


@dataclass(frozen=True)
class Change:
    """What set_flag() did: the flag's state before (None if it had no row) and after."""

    before: dict | None
    after: dict


_declared: dict[str, Flag] = {}
_last_warning = float("-inf")
_warning_lock = threading.Lock()


def _a_date(value, name: str) -> date:
    if not isinstance(value, date) or isinstance(value, datetime):
        raise TypeError(f"A flag's {name} is a date, not {value!r}.")
    return value


def declare(key: str, *, kind: str, owner: str, expires: date, default: bool, flip_by: date | None = None) -> str:
    """Declare a flag; return its key. Declaring the same flag twice alike is allowed, differently is not."""
    if not isinstance(key, str) or len(key) > MAX_KEY or not KEY.fullmatch(key):
        raise ValueError(f"A flag key is lowercase dot-separated segments of at most {MAX_KEY} characters: {key!r}.")
    if kind not in KINDS:
        raise ValueError(f"Flag {key}: the kind is one of {', '.join(KINDS)}, not {kind!r}.")
    if not isinstance(owner, str) or not owner.strip() or len(owner) > MAX_OWNER:
        raise ValueError(f"Flag {key}: the owner is a name of 1 to {MAX_OWNER} characters.")
    if not isinstance(default, bool):
        raise TypeError(f"Flag {key}: the default is True or False, not {default!r}.")
    _a_date(expires, "expiry")
    if flip_by is not None:
        _a_date(flip_by, "flip_by")
    elif kind == "shadow":
        raise ValueError(f"Flag {key}: a shadow flag declares the date it must flip by (flip_by).")
    flag = Flag(key, kind, owner, expires, default, flip_by)
    existing = _declared.setdefault(key, flag)
    if existing != flag:
        raise ValueError(f"Flag {key} is already declared differently: {existing}.")
    return key


def declared() -> Mapping[str, Flag]:
    """Every declared flag, by key (read-only)."""
    return MappingProxyType(_declared)


def discover() -> None:
    """Import every installed app's flags module, so each declares its flags. Called by ready()."""
    autodiscover_modules("flags")


def _flag(key: str) -> Flag:
    try:
        return _declared[key]
    except KeyError:
        raise LookupError(f"No flag {key!r} is declared: declare it in its module's flags.py.") from None


def bucket(key: str, user_id: str) -> int:
    """The user's bucket for this flag, 0 to 99, the same in every process."""
    digest = hashlib.sha256(f"{key}:{user_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") % 100


def _read_rows() -> dict[str, tuple[bool, int]]:
    from building_blocks.models import FeatureFlag

    rows = FeatureFlag.objects.values_list("flag_key", "enabled", "rollout_percent")
    return {key: (bool(enabled), percent) for key, enabled, percent in rows}


def _snapshot() -> dict[str, tuple[bool, int]]:
    snapshot = state.get(SNAPSHOT_KEY)
    if snapshot is None:
        snapshot = _read_rows()
        state.set(SNAPSHOT_KEY, snapshot, SNAPSHOT_SECONDS)
    return snapshot


def _warn_unavailable(key: str) -> None:
    """Log that the store is down, at most once every WARN_EVERY_SECONDS per process. Call it in an except block."""
    global _last_warning
    now = time.monotonic()
    with _warning_lock:
        if now - _last_warning < WARN_EVERY_SECONDS:
            return
        _last_warning = now
    logger.warning("feature flag store unavailable: %s and every other flag read their defaults", key, exc_info=True)


def is_on(key: str, *, user_id: str | None = None) -> bool:
    """Whether the declared flag is on, for this user if it's a percent rollout."""
    flag = _flag(key)
    try:
        row = _snapshot().get(key)
    except Exception:
        _warn_unavailable(key)
        return flag.default
    if row is None:
        return flag.default
    enabled, percent = row
    if not enabled:
        return False
    if percent >= 100:
        return True
    return user_id is not None and bucket(key, user_id) < percent


def overdue(flags: Iterable[Flag], today: date) -> list[str]:
    """Why each flag is overdue: a release flag past its expiry, or a shadow flag past its flip_by date."""
    found = []
    for flag in sorted(flags, key=lambda flag: flag.key):
        if flag.kind == "release" and flag.expires < today:
            found.append(f"{flag.key} (owner {flag.owner}): the release flag expired on {flag.expires}.")
        if flag.kind == "shadow" and flag.flip_by < today:
            found.append(f"{flag.key} (owner {flag.owner}): the shadow flag had to flip by {flag.flip_by}.")
    return found


def _midnight(day: date | None) -> datetime | None:
    return None if day is None else datetime(day.year, day.month, day.day, tzinfo=timezone.utc)


def _day(at: datetime | None) -> str | None:
    return None if at is None else at.astimezone(timezone.utc).date().isoformat()


def _state(row) -> dict:
    return {
        "enabled": bool(row.enabled),
        "rollout_percent": row.rollout_percent,
        "kind": row.kind,
        "owner": row.owner,
        "expires_at": _day(row.expires_at),
        "flip_by": _day(row.flip_by),
    }


def _forget_snapshot() -> None:
    try:
        state.delete(SNAPSHOT_KEY)
    except Exception:
        logger.warning(
            "feature flag snapshot not cleared: the change is saved, and shows within %s s", SNAPSHOT_SECONDS
        )


def set_flag(key: str, percent: int, *, reason: str, actor: str) -> Change:
    """Set a declared flag to a rollout percentage (0 is off, 100 is on), with its audit row, in one transaction.

    The row also takes the flag's kind, owner and dates from its declaration. A row that someone
    else creates at the same moment raises IntegrityError, and nothing is saved.
    """
    flag = _flag(key)
    if isinstance(percent, bool) or not isinstance(percent, int) or not 0 <= percent <= 100:
        raise ValueError(f"A rollout is a whole percentage from 0 to 100, not {percent!r}.")
    reason = reason.strip() if isinstance(reason, str) else ""
    if not reason or len(reason) > MAX_REASON:
        raise ValueError(f"A change gives its reason, in 1 to {MAX_REASON} characters.")
    actor = actor.strip() if isinstance(actor, str) else ""
    if not actor or len(actor) > MAX_ACTOR:
        raise ValueError(f"A change names who made it, in 1 to {MAX_ACTOR} characters.")
    return _write(flag, percent, reason=reason, actor=actor)


@command(OWNER)
def _write(flag: Flag, percent: int, *, reason: str, actor: str) -> Change:
    from building_blocks.models import FeatureFlag, FeatureFlagChange

    at = clock.now()
    row = FeatureFlag.objects.select_for_update().filter(flag_key=flag.key).first()
    before = None if row is None else _state(row)
    if row is None:
        row = FeatureFlag(flag_key=flag.key)
    row.kind, row.owner = flag.kind, flag.owner
    row.expires_at, row.flip_by = _midnight(flag.expires), _midnight(flag.flip_by)
    row.enabled, row.rollout_percent = percent > 0, percent
    row.updated_by, row.updated_at = actor, at
    row.save(force_insert=before is None)
    after = _state(row)
    FeatureFlagChange.objects.create(
        flag_key=flag.key, before_state=before, after_state=after, actor=actor, reason=reason, changed_at=at
    )
    transaction.on_commit(_forget_snapshot)
    return Change(before, after)
