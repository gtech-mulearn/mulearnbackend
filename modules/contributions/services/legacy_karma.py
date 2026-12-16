"""The ledger side of utils/karma.py's add_karma and remove_karma (issue 0095).

The legacy writers keep writing their karma_activity_log rows; these two commands keep the ledger
in step with them, so a row's karma moves a wallet through the ledger or the legacy way, never both.
Each answers the rows it handled, and the caller moves the wallets of the others as it did before.
Rows, not users: a user id from a request may be spelled differently from the stored one.

**record_legacy_awards** marks each new row as the classifier would (issue 0093): ``legacy`` /
``kal:<id>``, approved or rejected, generation 1 for an approval, flag on or off. That is the key
reconciliation (0100) and the backfill (0094) look for. Then, for a row that is approved with karma
above 0, whose user has a wallet and has ``contributions.ledger_writes`` on, it appends the award
under that key, which moves the wallet. The award names the row as its submission and carries its
task's organization and interest group, exactly as the backfill writes a legacy row's award, so an
admin's reverse_award puts the row in step either way. A row with karma 0 gets no award (decision
of 2026-12-15); a user without a wallet is left to the legacy path, which skips them or fails as it
does today.

**remove_legacy_awards** follows the ledger, not the flag: if the ledger holds a removed row's award,
under its key or naming the row as its submission, the ledger takes it back with a reversal, and the
row is handled; an award already reversed (by an admin) is handled and moves nothing more. A row the
ledger holds no award for is left to the legacy debit. So a user whose flag changed between the award
and its removal is debited once, the way they were credited. Once the backfill has written awards,
a removal reverses them even while the flag is off.

**Locks.** Rows, then wallets in user order, then the ledger, as every command takes them (ADR-041).
record_legacy_awards reads its rows FOR UPDATE, so a row another transaction deleted meanwhile is
never awarded. Before either command decides anything about the ledger it locks every wallet of the
call, in user order, including those the caller then moves the legacy way in the same transaction:
the backfill locks a wallet before it reads the user's rows and entries, so it never sees a row
between this decision and the caller's legacy write, and two calls never lock wallets in a cycle.
With the flag off for every user, record_legacy_awards locks no wallet, as add_karma didn't.
"""

from collections.abc import Iterable

from django.db.models import Q

from building_blocks import clock, flags
from building_blocks.ids import uuid7_str
from building_blocks.messaging import outbox
from building_blocks.persistence.command import command
from modules.contributions.contracts import KarmaAwarded, KarmaReversed
from modules.contributions.data.models import KarmaActivityLogRow, LedgerEntryRow, WalletRow
from modules.contributions.data.task_snapshot import TaskRow
from modules.contributions.domain import legacy
from modules.contributions.domain.errors import InvalidSourceRef
from modules.contributions.domain.keys import REVERSAL_PREFIX, direct_key, reversal_key
from modules.contributions.domain.ledger import EntryType, award_amount
from modules.contributions.domain.submission import Status
from modules.contributions.flags import LEDGER_WRITES
from modules.contributions.services.commands import (
    MAX_REASON_LENGTH,
    OWNER,
    _append_once,
    _entry_facts,
    _locked_wallet,
    _move_balance,
)

MARKED = ("source", "source_ref", "status", "award_generation")


def _reason(text: str | None) -> str | None:
    """A task's title as an entry's reason: trimmed to fit, or None when there is none."""
    text = (text or "").strip()[:MAX_REASON_LENGTH].strip()
    return text or None


def legacy_ref(row_id: str) -> str:
    """The ledger key of a legacy row's award: "kal:<karma_activity_log id>"."""
    return direct_key(legacy.LEGACY_KIND, row_id)


def _legacy_keys(row_ids) -> dict[str, str]:
    """Each row's legacy award key to the row's id. remove_karma deletes the latest row of any writer,
    and no award holds a key a row's id can't make: that row is matched by its submission only."""
    keys = {}
    for row_id in row_ids:
        try:
            keys[legacy_ref(row_id)] = row_id
        except InvalidSourceRef:
            continue
    return keys


def _wallets(user_ids, *, lock: bool) -> dict[str, str]:
    """Each of these users that has a wallet, folded, to the wallet's spelling of their id
    (wallet.user_id folds case and accents, so a request's spelling may not be the stored one).
    ``lock`` locks the wallets, in user order."""
    wallets = WalletRow.objects.filter(user_id__in={user_id for user_id in user_ids if user_id})
    if lock:
        wallets = wallets.select_for_update().order_by("user_id")
    return {user_id.casefold(): user_id for user_id in wallets.values_list("user_id", flat=True)}


def _attribution(task_ids) -> dict[str, tuple[str | None, str | None]]:
    """Each task id, folded, to its task's (org_id, ig_id) (task_list.id folds case and accents)."""
    return {
        task_id.casefold(): (org_id, ig_id)
        for task_id, org_id, ig_id in TaskRow.objects.filter(id__in=set(task_ids)).values_list("id", "org_id", "ig_id")
    }


def _awarded_for(row_id: str):
    """The KarmaAwarded event of a legacy row's award, which names the row as its submission."""

    def event(**facts) -> KarmaAwarded:
        return KarmaAwarded(**facts, submission_id=row_id)

    return event


@command(owner=OWNER)
def record_legacy_awards(row_ids, *, reason: str | None = None) -> frozenset[str]:
    """Mark the legacy rows the caller has just written and award the ones the ledger takes; answers
    the ids of the rows whose award the ledger holds, so the caller moves only the other wallets."""
    reason = _reason(reason)
    rows = list(
        KarmaActivityLogRow.objects.select_for_update()
        .filter(id__in=list(row_ids))
        .order_by("id")
        .only("id", "user_id", "task_id", "karma", "task_message_id", "peer_approved", "appraiser_approved", *MARKED)
    )
    for row in rows:
        if row.source is not None:
            continue  # classified already, by the classifier or an earlier call
        found = legacy.classify(
            row_id=row.id,
            task_message_id=row.task_message_id,
            task_id=row.task_id,
            peer_approved=row.peer_approved,
            appraiser_approved=row.appraiser_approved,
            karma=row.karma,
        )
        row.source, row.source_ref = found.source, found.source_ref
        row.status, row.award_generation = found.status.value, found.award_generation
        row.save(update_fields=list(MARKED))

    wanted = [
        row
        for row in rows
        if row.user_id
        and row.source == legacy.LEGACY
        and row.source_ref == legacy_ref(row.id)
        and row.status == Status.APPROVED.value
        and row.karma > 0
    ]
    # The rollout bucket is the stored id's, so a user is in or out whatever the spelling.
    stored = _wallets((row.user_id for row in wanted), lock=False) if wanted else {}
    if not any(flags.is_on(LEDGER_WRITES, user_id=user_id) for user_id in stored.values()):
        return frozenset()  # the flag is off for each of them: the caller moves every wallet
    stored = _wallets((row.user_id for row in rows), lock=True)
    tasks = _attribution(row.task_id for row in wanted if row.task_id)
    awarded = set()
    for row in sorted(wanted, key=lambda each: (each.user_id.casefold(), each.id)):
        user_id = stored.get(row.user_id.casefold())
        if user_id is None or not flags.is_on(LEDGER_WRITES, user_id=user_id):
            continue
        org_id, ig_id = tasks.get((row.task_id or "").casefold(), (None, None))
        _append_once(
            source=legacy.LEGACY,
            source_ref=row.source_ref,
            user_id=user_id,
            entry_type=EntryType.AWARD,
            amount=award_amount(row.karma),
            reason=reason,
            actor_id=None,
            event=_awarded_for(row.id),
            submission_id=row.id,
            org_id=org_id,
            ig_id=ig_id,
        )
        awarded.add(row.id)
    return frozenset(awarded)


@command(owner=OWNER)
def remove_legacy_awards(
    removed: Iterable[tuple[str, str]], *, removed_by: str | None = None, reason: str | None = None
) -> frozenset[str]:
    """Take back, through the ledger, the awards it holds for these deleted legacy rows, each given
    as (user id, row id); answers the ids of the rows whose award the ledger holds (reversed now or
    before), so the caller debits only the others."""
    removed = list(removed)
    if not removed:
        return frozenset()
    reason = _reason(reason)
    row_ids = [row_id for _, row_id in removed]
    _wallets((user_id for user_id, _ in removed), lock=True)
    keys = _legacy_keys(row_ids)
    # submission_id folds case and accents as the row ids do, so the database matched it that way.
    folded = {row_id.casefold(): row_id for row_id in row_ids}
    awards = list(
        LedgerEntryRow.objects.filter(entry_type=EntryType.AWARD.value)
        .filter(Q(submission_id__in=row_ids) | Q(source=legacy.LEGACY, source_ref__in=list(keys)))
        .order_by("user_id", "id")
    )
    handled = set()
    now = clock.now()
    for entry in awards:
        row_id = folded.get((entry.submission_id or "").casefold()) or keys[entry.source_ref]
        handled.add(row_id)
        wallet = _locked_wallet(entry.user_id)
        # A locking read, so a reversal committed while this waited for the wallet is seen (ADR-041).
        if LedgerEntryRow.objects.select_for_update().filter(reverses_entry_id=entry.id).exists():
            continue  # an admin reversed it already: nothing more to take back
        reversal = LedgerEntryRow(
            entry_uuid=uuid7_str(),
            user_id=entry.user_id,
            submission_id=entry.submission_id,
            entry_type=EntryType.REVERSAL.value,
            amount=-entry.amount,
            source=REVERSAL_PREFIX,
            source_ref=reversal_key(entry.id),
            reverses_entry_id=entry.id,
            period=entry.period,
            org_id=entry.org_id,
            ig_id=entry.ig_id,
            reason=reason,
            created_by=removed_by,
            created_at=now,
        )
        reversal.save()
        _move_balance(wallet, reversal.amount, now)
        outbox.publish(
            KarmaReversed(
                **_entry_facts(reversal), reversed_entry_id=entry.entry_uuid, submission_id=entry.submission_id
            )
        )
    return frozenset(handled)
