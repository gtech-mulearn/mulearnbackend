"""Retention of the messaging tables (issue 0063; 06-data-and-schema.md, "Soft deletion, audit and retention").

Published outbox rows and inbox rows are kept RETENTION (30 days), then deleted, BATCH rows at a
time with a short pause between batches. purge() does it; manage.py purge_messaging runs it by hand,
and the beat runs purge_daily on the bulk queue (mulearnbackend/celery_schedules.py).

What each statement deletes, and nothing else (WHERE):

- **outbox_event:** published_at set and before the cutoff. An unpublished row is never deleted,
  however old: the relay hasn't sent it yet.
- **inbox_record:** processed_at before the cutoff. inbox_record's primary key is
  (consumer, event_id), but Django sees only consumer (PartialKeyModel), so an ORM delete could
  match every row of a consumer: the statement here names the age condition itself. A redelivery
  of an event older than 30 days would run again; consumers are idempotent on their own keys too
  (05-events-and-background-work.md).
- **dead_letter** is never purged: a letter is resolved by a replay, never deleted
  (docs/runbooks/dead-letters.md).

How it deletes:

- One DELETE ... ORDER BY ... LIMIT per batch, in autocommit, so each batch commits on its own and
  holds its locks only while it runs. A purge inside a transaction is refused: it would hold them
  all to the end. Each statement walks its index (idx_outbox_event_pending,
  idx_inbox_record_processed_at) in order, never the table, and stops at the LIMIT; under READ
  COMMITTED a row it reads but doesn't delete is unlocked at once. The ORDER BY ends in the primary
  key, so a statement-based binlog deletes the same rows on a replica.
- MySQL only: DELETE with LIMIT isn't portable. On another database purge() refuses.
- A purge given a time budget starts no batch once it is used up, and the next run goes on: the
  daily task's budget keeps it under the bulk queue's time limit. The first batch always runs.
"""

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.db import connection

from building_blocks import clock
from building_blocks.scheduling import scheduled
from building_blocks.tasks import mu_task

logger = logging.getLogger(__name__)

RETENTION = timedelta(days=30)
BATCH = 5_000
PAUSE_SECONDS = 0.5
# The daily task starts no batch after this: well under the bulk queue's soft limit (1,500 s).
TASK_BUDGET_SECONDS = 1_200

# table -> (what may be deleted, the order of its index, ending in the primary key)
PURGED = {
    "outbox_event": ("published_at IS NOT NULL AND published_at < %s", "published_at, id"),
    "inbox_record": ("processed_at < %s", "processed_at, consumer, event_id"),
}


class PurgeInTransaction(RuntimeError):
    """purge() ran inside a transaction, which would hold every batch's locks to its end."""


@dataclass
class Purged:
    cutoff: datetime
    deleted: dict[str, int] = field(default_factory=dict)
    finished: bool = True  # False when the budget ran out with rows left


def purge(
    *,
    now: datetime | None = None,
    batch: int = BATCH,
    pause_seconds: float = PAUSE_SECONDS,
    budget_seconds: float | None = None,
    dry_run: bool = False,
    sleep=time.sleep,
) -> Purged:
    """Delete what PURGED allows from rows older than RETENTION; with dry_run, only count them."""
    if connection.vendor != "mysql":
        raise RuntimeError(
            f"purge_messaging deletes with DELETE ... LIMIT, so it needs MySQL, not {connection.vendor}."
        )
    if connection.in_atomic_block:
        raise PurgeInTransaction("purge() must run outside a transaction, so that each batch commits on its own.")
    if batch < 1:
        raise ValueError(f"batch is at least 1, not {batch}.")
    result = Purged(cutoff=(now or clock.now()) - RETENTION)
    cutoff = connection.ops.adapt_datetimefield_value(result.cutoff)
    deadline = None if budget_seconds is None else time.monotonic() + budget_seconds
    batches = 0
    for table, (where, order) in PURGED.items():
        if dry_run:
            with connection.cursor() as cursor:
                cursor.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", [cutoff])
                result.deleted[table] = cursor.fetchone()[0]
            continue
        result.deleted[table] = 0
        while True:
            if batches and deadline is not None and time.monotonic() >= deadline:
                result.finished = False
                break
            with connection.cursor() as cursor:
                cursor.execute(f"DELETE FROM {table} WHERE {where} ORDER BY {order} LIMIT %s", [cutoff, batch])
                deleted = cursor.rowcount
            batches += 1
            result.deleted[table] += deleted
            if deleted < batch:
                break
            sleep(pause_seconds)
        if not result.finished:
            break
    _log(result, dry_run)
    return result


def _log(result: Purged, dry_run: bool) -> None:
    # The message carries everything: LOG_FORMAT=text writes only the message.
    counts = ", ".join(f"{table} {count}" for table, count in result.deleted.items())
    logger.info(
        "messaging purge%s: %s %s rows older than %s%s",
        " (dry run)" if dry_run else "",
        "would delete" if dry_run else "deleted",
        counts,
        f"{result.cutoff:%Y-%m-%d %H:%M:%S} UTC",
        "" if result.finished else "; stopped at its time budget, the next run goes on",
        extra={"purged": result.deleted, "finished": result.finished},
    )


# Safe to run twice at once (building_blocks/scheduling.py): each run deletes only what PURGED allows.
@mu_task("bulk", idempotent=True, name="building_blocks.messaging.purge_daily")
@scheduled("messaging-purge-daily")
def purge_daily() -> dict[str, int]:
    """Daily: delete published outbox rows and inbox rows older than 30 days (issue 0063)."""
    return purge(budget_seconds=TASK_BUDGET_SECONDS).deleted
