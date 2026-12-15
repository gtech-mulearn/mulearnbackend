"""Classifies the karma_activity_log rows written before the ledger (issue 0093).

manage.py contributions_classify runs it, the first step of the backfill (issue 0094). Each row with
no source gets the source, source_ref, status and award_generation that domain.legacy gives it.

Rows are read in id order, in batches. In a real run each batch is one transaction: it locks the
batch's rows (SELECT ... FOR UPDATE), so the bot can't change a row's flags between the read and the
write, and commits before the next batch starts, so the locks stay short. A dry run reads without
locking and writes nothing.

A classified row is never changed again, because from then on the state machine owns its status.
A second run therefore writes nothing.

A row is left unclassified, and reported, when its reference:

- collides: another row has, or would get, the same (source, source_ref), which is UNIQUE. That
  happens when the bot recorded one message twice for the same task. A skip-level submission's
  rows, one per task of one message, have a reference each and don't collide;
- is invalid: the row's id can't make a key.
"""

from collections import Counter, defaultdict
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field

from django.db import transaction

from modules.contributions.data.models import KarmaActivityLogRow
from modules.contributions.domain import legacy
from modules.contributions.domain.errors import InvalidSourceRef
from modules.contributions.domain.keys import discord_ref

WRITTEN = ("source", "source_ref", "status", "award_generation")
# Rows per UPDATE: bulk_update() matches each row in a CASE, so smaller statements stay cheap.
UPDATE_CHUNK = 500


@dataclass
class Collision:
    """Rows that have, or would get, one reference."""

    source: str
    source_ref: str
    users: set[str] = field(default_factory=set)
    tasks: set[str] = field(default_factory=set)
    row_ids: set[str] = field(default_factory=set)

    def add(self, row_id: str, user_id: str, task_id: str) -> None:
        self.row_ids.add(row_id)
        self.users.add(user_id)
        self.tasks.add(task_id)

    @property
    def kind(self) -> str:
        # A reference names its task, so every row of a collision is for one task.
        return "different users" if len(self.users) > 1 else "duplicate rows"


@dataclass
class Report:
    dry_run: bool
    batches: int = 0
    scanned: int = 0
    already_classified: int = 0
    # (source, status) -> rows classified, or that a dry run would classify
    classified: Counter = field(default_factory=Counter)
    # legacy rows whose task_message_id is set but isn't a Discord message ("none", "AUTO_APPROVED", ...)
    not_a_message: int = 0
    collisions: dict[tuple[str, str], Collision] = field(default_factory=dict)
    collided: set[str] = field(default_factory=set)  # unclassified rows left in a collision
    invalid: dict[str, str] = field(default_factory=dict)  # row id -> why
    last_id: str | None = None
    finished: bool = False  # True once the last row of the table was read


def classify_karma_log(
    *,
    after_id: str | None = None,
    batch_size: int = 5000,
    max_batches: int | None = None,
    dry_run: bool = True,
    progress: Callable[[Report, int], None] | None = None,
) -> Report:
    """Classify the rows after ``after_id``, ``batch_size`` at a time, until the table or
    ``max_batches`` ends. ``progress(report, rows)`` is called after each batch commits."""
    report = Report(dry_run=dry_run)
    while max_batches is None or report.batches < max_batches:
        with nullcontext() if dry_run else transaction.atomic():
            rows = _read_batch(after_id, batch_size, lock=not dry_run)
            if rows:
                _classify_batch(rows, report, write=not dry_run)
        if not rows:
            report.finished = True
            break
        after_id = report.last_id = rows[-1].id
        report.batches += 1
        if progress is not None:
            progress(report, len(rows))
        if len(rows) < batch_size:
            report.finished = True
            break
    return report


def _read_batch(after_id: str | None, batch_size: int, *, lock: bool) -> list[KarmaActivityLogRow]:
    rows = KarmaActivityLogRow.objects.order_by("id").only(
        "id", "user_id", "task_id", "karma", "task_message_id", "peer_approved", "appraiser_approved", "source"
    )
    if after_id is not None:
        rows = rows.filter(id__gt=after_id)
    if lock:
        rows = rows.select_for_update()
    return list(rows[:batch_size])


def _classify_batch(rows: list[KarmaActivityLogRow], report: Report, *, write: bool) -> None:
    candidates = []
    for row in rows:
        report.scanned += 1
        if row.source is not None:
            report.already_classified += 1
            continue
        try:
            found = legacy.classify(
                row_id=row.id,
                task_message_id=row.task_message_id,
                task_id=row.task_id,
                peer_approved=row.peer_approved,
                appraiser_approved=row.appraiser_approved,
                karma=row.karma,
            )
        except InvalidSourceRef as error:
            report.invalid[row.id] = str(error)
            continue
        candidates.append((row, found))

    holders = _holders([found for _, found in candidates])
    classified = []
    for row, found in candidates:
        key = (found.source, found.source_ref)
        others = {row_id: owner for row_id, owner in holders.get(key, {}).items() if row_id != row.id}
        if others:
            collision = report.collisions.setdefault(key, Collision(*key))
            collision.add(row.id, row.user_id, row.task_id)
            for row_id, (user_id, task_id) in others.items():
                collision.add(row_id, user_id, task_id)
            report.collided.add(row.id)
            continue
        report.classified[(found.source, found.status.value)] += 1
        if found.source == legacy.LEGACY and row.task_message_id:
            report.not_a_message += 1
        row.source, row.source_ref = found.source, found.source_ref
        row.status, row.award_generation = found.status.value, found.award_generation
        classified.append(row)

    if write and classified:
        KarmaActivityLogRow.objects.bulk_update(classified, WRITTEN, batch_size=UPDATE_CHUNK)


def _holders(found: list[legacy.Classification]) -> dict[tuple[str, str], dict[str, tuple[str, str]]]:
    """For each reference, every row (id -> (user id, task id)) that has it or would get it."""
    holders: dict[tuple[str, str], dict[str, tuple[str, str]]] = defaultdict(dict)

    # Every row recorded from one of the batch's messages for the same task would get the same
    # reference. The column folds case and accents, so the match is made again here on the exact
    # message id, and the reference rebuilt from it.
    wanted = {each.source_ref for each in found if each.source == legacy.DISCORD}
    message_ids = {source_ref.split(":")[1] for source_ref in wanted}
    if message_ids:
        rows = KarmaActivityLogRow.objects.filter(task_message_id__in=message_ids)
        for row_id, task_message_id, user_id, task_id in rows.values_list(
            "id", "task_message_id", "user_id", "task_id"
        ):
            message_id = legacy.discord_message_id(task_message_id)
            if message_id not in message_ids:
                continue
            try:
                source_ref = discord_ref(message_id, task_id)
            except InvalidSourceRef:
                continue  # a row that can't make a key is reported as invalid, never a holder
            if source_ref in wanted:
                holders[(legacy.DISCORD, source_ref)][row_id] = (user_id, task_id)

    # Rows that already have one of the references. source_ref is ascii_bin, which ignores trailing
    # spaces as UNIQUE does, so a stored reference is matched without them.
    refs: dict[str, set[str]] = defaultdict(set)
    for each in found:
        refs[each.source].add(each.source_ref)
    for source, wanted in refs.items():
        rows = KarmaActivityLogRow.objects.filter(source=source, source_ref__in=wanted)
        for row_id, source_ref, user_id, task_id in rows.values_list("id", "source_ref", "user_id", "task_id"):
            holders[(source, source_ref.rstrip(" "))][row_id] = (user_id, task_id)
    return holders
