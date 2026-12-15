"""Dry runs: commands whose writes are always rolled back (issue 0091).

    with dry_run():
        result = record_submission(principal=principal, task_id=task_id, ...)

Whatever the block does in the database is undone when it ends, however it ends: the rows it
wrote, the outbox events it published, any wallet it moved. The transaction.on_commit() callbacks
it registered never run, so neither does anything a command defers to them, such as a Celery task
or a cache write (persistence/command.py). What the block returns is what its commands would have
done; ids in it name rows that don't exist.

- **A sanctioned transaction.** The command guard doesn't count the block as one legacy code
  opened, so a command inside it runs as it would on its own.
- **Locks are real.** Commands inside take their row locks and hold them until the rollback, so a
  dry run waits for real writers and they wait for it, as the real call would.
- **No deadlock retry.** A command retries a deadlock only when it opens the transaction itself,
  so inside a dry run it re-raises.
- **Never inside a command:** rolling back part of a command's transaction would leave the rest of
  it half done, so dry_run() raises RuntimeError there.
- **One database:** the default one, which every module writes.
"""

from collections.abc import Iterator
from contextlib import contextmanager

from django.db import transaction

from building_blocks.persistence.command import DRY_RUN_MARK, current_owners


@contextmanager
def dry_run() -> Iterator[None]:
    """Run the block in a transaction, or a savepoint inside one, that is always rolled back."""
    if current_owners():
        raise RuntimeError("dry_run() inside a command would roll back only part of its transaction.")
    block = transaction.atomic()
    setattr(block, DRY_RUN_MARK, True)
    with block:
        try:
            yield
        finally:
            transaction.set_rollback(True)
