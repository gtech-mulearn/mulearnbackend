"""Opening balances and the award backfill (issue 0094): the ledger starts out equal to the wallets.

manage.py contributions_backfill runs it, after contributions_classify (issue 0093). For each user
with a wallet, in user-id order, it appends:

- an ``award`` entry for each classified approved row with karma above zero whose award the ledger
  doesn't hold yet, keyed as appraise keys it, award_key(source_ref, award_generation). An approved
  row with karma 0 gets none (decision of 2026-12-15);
- a ``penalty`` entry for each row the classifier made ``rejected`` because its karma is negative:
  a legacy negative-karma penalty, which took that karma from the wallet. It is keyed with the row's
  own reference, which no award can take: a rejection is final;
- one ``opening`` entry, keyed "opening:<user id>", equal to wallet.karma minus the user's ledger
  sum with those entries, so the sum equals the balance exactly. It is the karma the rows don't
  explain: rows the classifier left out, intern karma, and changes no row records.

An award or penalty carries its row's IST month, from created_at as the legacy monthly board counts
it, and its task's organization and interest group. The opening carries the month the backfill ran:
its karma was earned in no month the ledger knows, so period totals leave openings out.

**One transaction per user,** which first locks the user's wallet, as every command does before it
appends an entry, so no award, reversal or penalty for the user lands between the reads and the
writes. The user's rows aren't locked: a command locks a submission before its wallet, so it waits
on the wallet for this transaction, and until then the rows' committed state is the one the wallet
holds.

**Held for review.** A user whose opening would be below zero gets no entries and is listed: their
wallet holds less than their rows explain. Someone corrects the wallet, and the backfill runs again
for them (decision of 2026-12-15). So is a user whose row's key another member's entry holds.

**Idempotent.** A user with an opening entry is done, and a second run writes nothing for them.
Drift that appears later is corrected with adjust (issue 0086), never by changing the opening. The
backfill moves no balance and publishes no event: its entries describe karma already in the wallets.

**Throttled.** Before each batch it reads Threads_running. Above the limit it pauses, and if the
server is still busy after three pauses in a row, it stops cleanly between batches.
"""

import time
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum

from django.db import IntegrityError, connection
from django.db.models import Q, Sum

from building_blocks import clock
from building_blocks.ids import uuid7_str
from building_blocks.persistence.command import command
from modules.contributions.data.models import KarmaActivityLogRow, LedgerEntryRow, WalletRow
from modules.contributions.data.task_snapshot import TaskRow
from modules.contributions.domain.errors import InvalidAmount, InvalidSourceRef
from modules.contributions.domain.keys import award_key, direct_key
from modules.contributions.domain.ledger import MAX_AMOUNT, EntryType, award_amount, penalty_amount
from modules.contributions.domain.submission import Status
from modules.contributions.services.commands import OWNER

OPENING_SOURCE = "opening"
PENALTY_REASON = "Negative karma recorded before the ledger."
OPENING_REASON = "The balance when the ledger started, less the entries backfilled for it."

MAX_PAUSES = 3  # pauses in a row before the run stops
PAUSE_SECONDS = 30
MAX_THREADS_RUNNING = 25


@dataclass(frozen=True)
class _Opened:
    """A user's entries: the backfilled awards and penalties, then the opening."""

    entries: list[LedgerEntryRow]
    already_in_ledger: int  # rows whose entry the ledger held already


@dataclass(frozen=True)
class _Held:
    why: str


class _Skipped(Enum):
    ALREADY_OPENED = "already opened"
    GONE = "gone"  # the wallet was deleted after its batch was read


@dataclass
class Report:
    dry_run: bool
    batches: int = 0
    scanned: int = 0  # wallets read
    opened: int = 0  # users given their opening entry, or who would be
    already_opened: int = 0
    entries: Counter = field(default_factory=Counter)  # entry type -> entries written, or that would be
    karma: Counter = field(default_factory=Counter)  # entry type -> the karma they add up to
    already_in_ledger: int = 0
    gone: int = 0
    held: dict[str, str] = field(default_factory=dict)  # user id -> why
    pauses: int = 0
    busy: bool = False  # stopped because Threads_running stayed above the limit
    last_user_id: str | None = None  # the last user of the last batch done
    finished: bool = False  # True once the last wallet was read


def threads_running() -> int:
    """The server's Threads_running: the statements running now, this one included."""
    with connection.cursor() as cursor:
        cursor.execute("SHOW GLOBAL STATUS LIKE 'Threads_running'")
        _, value = cursor.fetchone()
    return int(value)


def backfill_ledger(
    *,
    after_user_id: str | None = None,
    batch_size: int = 1000,
    max_batches: int | None = None,
    dry_run: bool = True,
    max_threads_running: int = MAX_THREADS_RUNNING,
    progress: Callable[[Report, int], None] | None = None,
    load: Callable[[], int] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Report:
    """Backfill the users after ``after_user_id``, ``batch_size`` wallets at a time, until the
    wallets or ``max_batches`` end, or the server stays busy. ``progress(report, users)`` is called
    after each batch. ``load`` reads the server's load, threads_running() unless given."""
    load = load or threads_running
    report = Report(dry_run=dry_run)
    while max_batches is None or report.batches < max_batches:
        if not _quiet(report, max_threads_running, load, sleep):
            report.busy = True
            break
        wallets = WalletRow.objects.order_by("user_id")
        if after_user_id is not None:
            wallets = wallets.filter(user_id__gt=after_user_id)
        user_ids = list(wallets.values_list("user_id", flat=True)[:batch_size])
        if not user_ids:
            report.finished = True
            break
        for user_id in user_ids:
            _backfill_user(user_id, report, dry_run=dry_run)
        after_user_id = report.last_user_id = user_ids[-1]
        report.batches += 1
        if progress is not None:
            progress(report, len(user_ids))
        if len(user_ids) < batch_size:
            report.finished = True
            break
    return report


def _quiet(report: Report, limit: int, load: Callable[[], int], sleep: Callable[[float], None]) -> bool:
    """Whether Threads_running is at most ``limit``, after at most MAX_PAUSES pauses."""
    pauses = 0
    while load() > limit:
        if pauses == MAX_PAUSES:
            return False
        pauses += 1
        report.pauses += 1
        sleep(PAUSE_SECONDS)
    return True


def _backfill_user(user_id: str, report: Report, *, dry_run: bool) -> None:
    report.scanned += 1
    try:
        outcome = _plan(user_id, lock=False) if dry_run else _open(user_id)
    except IntegrityError:
        # A key this user's entries need was taken after the reads, by another member's entry:
        # the transaction rolled back, and a run for this user again reports who holds it.
        outcome = _Held("A key this user's entries need was taken while the backfill ran: run it again.")
    if outcome is _Skipped.ALREADY_OPENED:
        report.already_opened += 1
    elif outcome is _Skipped.GONE:
        report.gone += 1
    elif isinstance(outcome, _Held):
        report.held[user_id] = outcome.why
    else:
        report.opened += 1
        report.already_in_ledger += outcome.already_in_ledger
        for entry in outcome.entries:
            report.entries[entry.entry_type] += 1
            report.karma[entry.entry_type] += entry.amount


@command(owner=OWNER)
def _open(user_id: str) -> _Opened | _Held | _Skipped:
    """One user's backfill, in its own transaction, under the wallet's lock."""
    outcome = _plan(user_id, lock=True)
    if isinstance(outcome, _Opened):
        LedgerEntryRow.objects.bulk_create(outcome.entries)
    return outcome


def _plan(user_id: str, *, lock: bool) -> _Opened | _Held | _Skipped:
    """The entries the user's backfill appends, or why it appends none. ``lock`` locks the wallet
    first; a dry run reads without locking."""
    wallets = WalletRow.objects.filter(user_id=user_id).only("id", "karma", "user_id")
    wallet = (wallets.select_for_update() if lock else wallets).first()
    if wallet is None:
        return _Skipped.GONE
    # wallet.user_id folds case and accents: entries take the stored spelling, never the id given.
    user_id = wallet.user_id
    try:
        opening_ref = direct_key(OPENING_SOURCE, user_id)
    except InvalidSourceRef:
        return _Held("Its user id can't make a ledger key.")
    # Reads after the wallet lock see every entry committed for the user: each command that appends
    # one locks the wallet first.
    if LedgerEntryRow.objects.filter(source=OPENING_SOURCE, source_ref=opening_ref).exists():
        return _Skipped.ALREADY_OPENED

    rows = list(_rows(user_id))
    try:
        keyed = [(row, _key(row)) for row in rows]
    except InvalidSourceRef as error:
        return _Held(f"A row's key isn't valid: {error}")
    held, mine = _holders(user_id, [key for _, key in keyed])
    tasks = _attribution({row.task_id for row in rows})
    now = clock.now()
    entries, already = [], 0
    for row, key in keyed:
        if key in mine:
            already += 1  # appraise, or a system award, wrote it: the ledger sum counts it
            continue
        if key in held:
            return _Held(f"Row {row.id}'s key {key[0]} {key[1]} is held by another member's entry.")
        try:
            entries.append(_entry(row, key, user_id, tasks.get(row.task_id, (None, None)), now))
        except InvalidAmount as error:
            return _Held(f"Row {row.id}'s karma {row.karma} can't be an entry: {error}")

    explained = _ledger_sum(user_id) + sum(entry.amount for entry in entries)
    opening = wallet.karma - explained
    if opening < 0:
        return _Held(
            f"Its opening entry would be {opening}: the wallet holds {wallet.karma}, "
            f"and its entries would add up to {explained}."
        )
    if opening > MAX_AMOUNT:
        return _Held(f"Its opening entry would be {opening}, more than an entry holds ({MAX_AMOUNT}).")
    entries.append(
        LedgerEntryRow(
            entry_uuid=uuid7_str(),
            user_id=user_id,
            entry_type=EntryType.OPENING.value,
            amount=opening,
            source=OPENING_SOURCE,
            source_ref=opening_ref,
            period=clock.period_key(now),
            reason=OPENING_REASON,
            created_at=now,
        )
    )
    return _Opened(entries, already)


def _rows(user_id: str):
    """The user's classified rows that moved their wallet: approvals with karma, and penalties."""
    approved = Q(status=Status.APPROVED.value, award_generation__gte=1, karma__gt=0)
    penalized = Q(status=Status.REJECTED.value, karma__lt=0)
    return (
        KarmaActivityLogRow.objects.filter(user_id=user_id, source__isnull=False)
        .filter(approved | penalized)
        .order_by("created_at", "id")
        .only("id", "task_id", "karma", "source", "source_ref", "status", "award_generation", "created_at")
    )


def _key(row: KarmaActivityLogRow) -> tuple[str, str]:
    """The (source, source_ref) of a row's entry: its current award, or its penalty."""
    if row.status == Status.APPROVED.value:
        return row.source, award_key(row.source_ref, row.award_generation)
    return row.source, row.source_ref


def _holders(user_id: str, keys: list[tuple[str, str]]) -> tuple[set, set]:
    """The keys the ledger holds, and those of them the user's own entries hold.

    The key columns are ascii_bin, so keys match exactly. user_id folds case and accents, so the
    database, not Python, decides whose entry is the user's."""
    refs = defaultdict(set)
    for source, source_ref in keys:
        refs[source].add(source_ref)
    held, mine = set(), set()
    for source, wanted in refs.items():
        entries = LedgerEntryRow.objects.filter(source=source, source_ref__in=wanted)
        held |= {(source, ref) for ref in entries.values_list("source_ref", flat=True)}
        mine |= {(source, ref) for ref in entries.filter(user_id=user_id).values_list("source_ref", flat=True)}
    return held, mine


def _attribution(task_ids: set[str]) -> dict[str, tuple[str | None, str | None]]:
    """Each task's (organization, interest group), for the entries of its rows."""
    if not task_ids:
        return {}
    rows = TaskRow.objects.filter(id__in=task_ids).values_list("id", "org_id", "ig_id")
    return {task_id: (org_id, ig_id) for task_id, org_id, ig_id in rows}


def _entry(row: KarmaActivityLogRow, key: tuple[str, str], user_id: str, attribution: tuple, now) -> LedgerEntryRow:
    if row.status == Status.APPROVED.value:
        entry_type, amount, reason = EntryType.AWARD, award_amount(row.karma), None
    else:
        entry_type, amount, reason = EntryType.PENALTY, penalty_amount(-row.karma), PENALTY_REASON
    org_id, ig_id = attribution
    source, source_ref = key
    return LedgerEntryRow(
        entry_uuid=uuid7_str(),
        user_id=user_id,
        submission_id=row.id,
        entry_type=entry_type.value,
        amount=amount,
        source=source,
        source_ref=source_ref,
        period=clock.period_key(row.created_at),
        org_id=org_id,
        ig_id=ig_id,
        reason=reason,
        created_at=now,
    )


def _ledger_sum(user_id: str) -> int:
    return LedgerEntryRow.objects.filter(user_id=user_id).aggregate(total=Sum("amount"))["total"] or 0
