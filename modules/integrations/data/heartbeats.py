"""Where heartbeats are kept: the state cache, which never evicts (issue 0101, ADR-043).

One entry per client, its latest heartbeat, kept a week: long enough to read a silence of days
back, short enough that a retired client's entry goes.

**The latest stays the latest.** Two heartbeats of one client can be saved at once by two web
processes, and the one received first can be saved last. save() compares under a claim on the
client (building_blocks.cache.claim): it reads what is kept, and writes only if nothing received
later is kept already. The claim covers one read and one write. A save that finds it taken tries
again a few times, waiting 0.08 s in all, then gives up (BUSY) and keeps nothing: if the other save
held the claim that long, a slow state cache, it may be the earlier heartbeat that is kept.

**A fast clock doesn't freeze the entry.** Each web host stamps a heartbeat with its own clock. A
kept time more than FUTURE_SECONDS after this heartbeat's can't be a later heartbeat, as no save
takes that long, so it is a host whose clock runs fast, and this heartbeat replaces it.
"""

import logging
import time
from datetime import datetime, timedelta

from building_blocks.cache import claim, let_go, state

logger = logging.getLogger(__name__)

KEPT_SECONDS = 7 * 24 * 3600
# A claim lapses after this long, so a process that dies holding one doesn't stop every later save.
CLAIM_SECONDS = 5
# A save that finds the claim taken tries this many times in all, waiting WAIT_SECONDS between tries.
TRIES = 5
WAIT_SECONDS = 0.02
FUTURE_SECONDS = 60

KEPT = "kept"
STALE = "stale"  # a heartbeat received later is kept already
BUSY = "busy"  # another save held the claim through every try


def key(client: str) -> str:
    return f"integrations:heartbeat:{client}"


def _claim_key(client: str) -> str:
    return f"{key(client)}:saving"


def _received_at(fields) -> datetime | None:
    """When a kept heartbeat was received, or None for nothing kept or a shape this code doesn't
    write (no time, or one without an offset, which can't be compared): anything replaces those."""
    try:
        at = datetime.fromisoformat(fields["receivedAt"])
    except (KeyError, TypeError, ValueError):
        return None
    return at if at.utcoffset() is not None else None


def save(client: str, fields: dict) -> str:
    """Keep ``fields`` as ``client``'s latest heartbeat unless one received later is kept.

    ``fields["receivedAt"]`` is an ISO 8601 time with its offset. Answers KEPT, STALE or BUSY."""
    received_at = datetime.fromisoformat(fields["receivedAt"])
    claim_key = _claim_key(client)
    for attempt in range(TRIES):
        token = claim(state, claim_key, CLAIM_SECONDS)
        if token is not None:
            break
        if attempt < TRIES - 1:
            time.sleep(WAIT_SECONDS)
    else:
        return BUSY
    try:
        kept_at = _received_at(state.get(key(client)))
        if kept_at is not None and received_at < kept_at <= received_at + timedelta(seconds=FUTURE_SECONDS):
            return STALE
        state.set(key(client), fields, timeout=KEPT_SECONDS)
        return KEPT
    finally:
        try:
            let_go(state, claim_key, token)
        except Exception:  # the claim lapses by itself; what was kept stays kept
            logger.warning("Could not let go of %s's heartbeat claim; it lapses in %s s", client, CLAIM_SECONDS)


def load(client: str) -> dict | None:
    return state.get(key(client))
