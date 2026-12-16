"""The contributions commands (issues 0084 onwards, ADR-004, ADR-018).

Each is a @command: one transaction, which locks the rows it decides on in one order, the
submission row, then the wallet row, then ledger rows, and publishes its events through the outbox
in the same transaction. A command calls require() before it changes anything. award_direct is the
exception: it has no principal, because only system code calls it (consumers and the legacy writers
moving onto this module).

**Replays.** A command repeated after it took effect writes and publishes nothing and returns
``created=False``: record_submission finds the submission its reference already names, and a
decision the state machine (domain/submission.py) says is already made is left as it is.

**The legacy flags stay in step.** Until the legacy readers move, the dashboard and the Discord bot
read a submission's state from peer_approved, appraiser_approved and karma, so a command that
changes ``status`` writes them as the bot would: a peer approval sets peer_approved TRUE; an
approval sets appraiser_approved TRUE and karma to the award; a reversal sets appraiser_approved
back to NULL and karma to 0, as the bot's _reverse_award does; a rejection, which the bot never
makes, sets appraiser_approved FALSE. Each records its actor in the matching *_by column.

**Wallets.** wallet.karma is the ledger's projection, changed by F() under the wallet's row lock in
the transaction that appends the entry. A member without a wallet can't be awarded or debited
(WalletMissing): signup creates wallets, and opening one moves here with issue 0099.

**What the bot decided.** Until its appraisal switch, the bot approves submissions itself, setting
appraiser_approved but never ``status``, and the classifier (issue 0093) never revisits a row. A
submission whose ``status`` says it waits but whose appraiser_approved is TRUE has been decided by
the bot, so no command decides it again (decision of 2026-12-15).
"""

from collections.abc import Callable
from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import IntegrityError, transaction
from django.db.models import F

from building_blocks import clock
from building_blocks.authz.core import NotAllowed, Principal, require
from building_blocks.ids import uuid7_str
from building_blocks.messaging import outbox
from building_blocks.messaging.events import IntegrationEvent
from building_blocks.persistence.command import command
from modules.contributions.contracts import (
    AwardResult,
    EntryResult,
    KarmaAdjusted,
    KarmaAwarded,
    KarmaPenalized,
    KarmaReversed,
    ReversalResult,
    SubmissionApproved,
    SubmissionPeerApproved,
    SubmissionRecorded,
    SubmissionRejected,
    SubmissionResult,
)
from modules.contributions.data.models import KarmaActivityLogRow, LedgerEntryRow, WalletRow
from modules.contributions.data.task_snapshot import TaskRow
from modules.contributions.domain import submission as rules
from modules.contributions.domain.errors import (
    EntryNotFound,
    InvalidAmount,
    InvalidDecision,
    InvalidProof,
    InvalidReason,
    InvalidSourceRef,
    InvalidTransition,
    SelfAdjustmentNotAllowed,
    SourceRefTaken,
    SubmissionNotFound,
    TaskNotAvailable,
    WalletMissing,
)
from modules.contributions.domain.keys import (
    DISCORD,
    REVERSAL_PREFIX,
    award_key,
    check_source,
    check_submission_ref,
    direct_key,
    discord_ref,
    generation_of,
    reversal_key,
)
from modules.contributions.domain.ledger import (
    EntryType,
    adjustment_amount,
    adjustment_delta,
    approval_amount,
    award_amount,
    penalty_amount,
    reversal_amount,
)
from modules.contributions.policies import appraiser_scope

OWNER = "contributions"
MAX_PROOF_LENGTH = 500  # karma_activity_log.proof_link
_LINK = URLValidator(schemes=["http", "https"])


def _proof(proof: str | None) -> str | None:
    """A proof link, http or https, or None: a Discord submission's proof is its message."""
    if proof is None:
        return None
    link = proof.strip() if isinstance(proof, str) else ""
    if not link or len(link) > MAX_PROOF_LENGTH:
        raise InvalidProof()
    try:
        _LINK(link)
    except ValidationError:
        raise InvalidProof() from None
    return link


def _task(task_id: str) -> TaskRow | None:
    """The task ``task_id`` names exactly, in any state. task_list.id folds case, but a reference
    doesn't, so a task id in another case would make a second key for the same submission."""
    if not isinstance(task_id, str) or not task_id:
        return None
    rows = TaskRow.objects.filter(id=task_id)
    return next((task for task in rows if task.id == task_id), None)


def _message_id(source: str, source_ref: str, task_id: str) -> str | None:
    """The Discord message a submission was recorded from, or None for any other source.

    A Discord reference names its message and its task, "discord:<message id>:<task id>"
    (keys.discord_ref), so each task of a skip-level message is a submission of its own."""
    if source != DISCORD:
        return None
    _, _, rest = source_ref.partition(":")
    message_id, _, _ = rest.partition(":")
    if discord_ref(message_id, task_id) != source_ref:
        raise InvalidSourceRef('A Discord reference is "discord:<message id>:<task id>", for the task submitted.')
    return message_id


def _result(row: KarmaActivityLogRow, *, created: bool) -> SubmissionResult:
    return SubmissionResult(
        submission_id=row.id, status=row.status, award_generation=row.award_generation, created=created
    )


def _recorded(source: str, source_ref: str, *, lock: bool = False) -> KarmaActivityLogRow | None:
    """The submission a reference names, if one is recorded. A locking read sees the latest
    committed row at any isolation level. The backend runs READ COMMITTED (ADR-041), where a plain
    read does too, but under REPEATABLE READ, the server's default, a plain read sees the
    transaction's first snapshot."""
    rows = KarmaActivityLogRow.objects.filter(source=source, source_ref=source_ref)
    return (rows.select_for_update() if lock else rows).first()


def _replay(existing: KarmaActivityLogRow, *, user_id: str, task_id: str) -> SubmissionResult:
    """The submission a reference already names, if it is this member's of this task."""
    if existing.user_id != user_id or existing.task_id != task_id:
        raise SourceRefTaken()
    return _result(existing, created=False)


@command(owner=OWNER)
def record_submission(
    *, principal: Principal, task_id: str, source: str, source_ref: str, proof: str | None = None
) -> SubmissionResult:
    """Record ``principal``'s submission of ``task_id``, from channel ``source``.

    Idempotent on (source, source_ref): recording a reference again returns its submission with
    ``created=False``, if it is the same member's submission of the same task, and refuses it
    (SourceRefTaken) otherwise. The submission starts ``submitted`` with karma 0, as the bot
    records one: its karma is set when it is approved. A reference whose key a system award already
    holds in the ledger is refused too, as its approval could never be written. Publishes
    SubmissionRecorded."""
    require(principal, "contributions.record_submission")
    check_submission_ref(source, source_ref)
    task = _task(task_id)
    if task is None:
        raise TaskNotAvailable()
    message_id = _message_id(source, source_ref, task_id)
    proof = _proof(proof)
    user_id = principal.user_id

    existing = _recorded(source, source_ref)
    if existing is not None:  # a replay is answered even after its task closes
        return _replay(existing, user_id=user_id, task_id=task_id)
    if not task.active or task.is_deleted:
        raise TaskNotAvailable()
    if LedgerEntryRow.objects.filter(source=source, source_ref=source_ref).exists():
        # A system award holds the key this submission's first award would take (award_key).
        raise SourceRefTaken()

    now = clock.now()
    row = KarmaActivityLogRow(
        id=uuid7_str(),
        user_id=user_id,
        task_id=task_id,
        karma=0,
        task_message_id=message_id,
        proof_link=proof,
        source=source,
        source_ref=source_ref,
        status=rules.Status.SUBMITTED.value,
        award_generation=0,
        created_by=user_id,
        created_at=now,
        updated_by=user_id,
        updated_at=now,
    )
    try:
        with transaction.atomic():  # a savepoint: a lost race leaves the command's transaction usable
            row.save(force_insert=True)
    except IntegrityError:
        # Another request recorded the reference after the read above, and its row is committed
        # now: the insert waited for it. A locking read finds it at any isolation level.
        existing = _recorded(source, source_ref, lock=True)
        if existing is None:
            raise
        return _replay(existing, user_id=user_id, task_id=task_id)

    outbox.publish(
        SubmissionRecorded(
            aggregate_type="submission", aggregate_id=row.id, user_id=user_id, task_id=task_id, channel=source
        )
    )
    return _result(row, created=True)


def _locked_submission(submission_id: str) -> KarmaActivityLogRow:
    """The submission, locked: every decision reads and writes it under this lock."""
    row = KarmaActivityLogRow.objects.select_for_update().filter(id=submission_id).first() if submission_id else None
    if row is None:
        raise SubmissionNotFound()
    if row.status is None:
        raise InvalidTransition("This submission hasn't been classified yet, so the Discord bot still decides it.")
    return row


# A submission in these states waits for an appraiser's decision: pending, or reversed and open to
# a re-award. A reversal sets appraiser_approved back to NULL, so the bot can approve it again too.
_AWAITING = frozenset(status.value for status in (*rules.PENDING, rules.Status.REVERSED))


def _not_decided_by_the_bot(row: KarmaActivityLogRow) -> None:
    """Refuse to change a submission the bot approved after it was classified or reversed: its
    status still waits, but its appraiser_approved is TRUE. Checked after the state machine, so its
    own checks, self-approval first, come before this one."""
    if row.status in _AWAITING and row.appraiser_approved is True:
        raise InvalidTransition("The Discord bot has already decided this submission.")


@command(owner=OWNER)
def peer_approve(*, principal: Principal, submission_id: str) -> SubmissionResult:
    """``principal`` approves another member's submission as a peer: advice for its appraiser.

    Only before the appraiser decides, never one's own, and a second peer approval changes nothing.
    Publishes SubmissionPeerApproved."""
    require(principal, "contributions.peer_approve")
    row = _locked_submission(submission_id)
    decision = rules.peer_approve(
        state=row.status, generation=row.award_generation, approver_id=principal.user_id, owner_id=row.user_id
    )
    if not decision.changed:
        return _result(row, created=False)
    _not_decided_by_the_bot(row)

    row.status = decision.status.value
    row.peer_approved, row.peer_approved_by = True, principal.user_id
    row.updated_by, row.updated_at = principal.user_id, clock.now()
    row.save(update_fields=["status", "peer_approved", "peer_approved_by", "updated_by", "updated_at"])
    outbox.publish(
        SubmissionPeerApproved(
            aggregate_type="submission",
            aggregate_id=row.id,
            user_id=row.user_id,
            task_id=row.task_id,
            approver_id=principal.user_id,
        )
    )
    return _result(row, created=True)


# Appraisal, reversal and system awards (issue 0085)

APPROVE, REJECT = "approve", "reject"
MAX_REASON_LENGTH = 255  # karma_ledger_entry.reason


@dataclass(frozen=True)
class _Appraised:
    """What contributions.appraise decides on: the interest group of the submission's task."""

    ig_id: str | None


def _reason(reason: str | None, *, required: bool) -> str | None:
    if reason is None and not required:
        return None
    text = reason.strip() if isinstance(reason, str) else ""
    if not text or len(text) > MAX_REASON_LENGTH:
        raise InvalidReason()
    return text


def _locked_wallet(user_id: str) -> WalletRow:
    """The member's wallet, locked: every balance change in this module happens under it.

    wallet.user_id folds case and accents, so the user id given may be another spelling of the
    one stored. Compare and store ``wallet.user_id``, never the id given."""
    wallet = WalletRow.objects.select_for_update().filter(user_id=user_id).only("id", "karma", "user_id").first()
    if wallet is None:
        raise WalletMissing()
    return wallet


def _move_balance(wallet: WalletRow, amount: int, now) -> None:
    WalletRow.objects.filter(id=wallet.id).update(karma=F("karma") + amount, karma_last_updated_at=now, updated_at=now)


def _entry_facts(entry: LedgerEntryRow) -> dict:
    """The fields every ledger event carries (contracts.py), and its subject, from its entry."""
    return {
        "aggregate_type": "karma_entry",
        "aggregate_id": entry.entry_uuid,
        "user_id": entry.user_id,
        "amount": entry.amount,
        "entry_id": entry.entry_uuid,
        "period": entry.period,
        "org_id": entry.org_id,
        "ig_id": entry.ig_id,
    }


def _award_entry(row: KarmaActivityLogRow) -> LedgerEntryRow | None:
    """The award of the submission's current generation, or None: a legacy approval with karma 0
    has none (decision of 2026-12-15)."""
    if row.award_generation < 1:
        return None
    return LedgerEntryRow.objects.filter(
        source=row.source, source_ref=award_key(row.source_ref, row.award_generation)
    ).first()


def _appraisal(row: KarmaActivityLogRow, entry: LedgerEntryRow | None, *, created: bool) -> AwardResult:
    return AwardResult(
        submission_id=row.id,
        status=row.status,
        award_generation=row.award_generation,
        entry_id=entry.entry_uuid if entry is not None else None,
        amount=entry.amount if entry is not None else 0,
        created=created,
    )


@command(owner=OWNER)
def appraise(
    *, principal: Principal, submission_id: str, expected_generation: int, decision: str, amount: int | None = None
) -> AwardResult:
    """An appraiser approves or rejects a submission's ``expected_generation`` (domain/submission.py).

    An approval appends the award entry, keyed with award_key, adds it to the wallet and publishes
    SubmissionApproved and KarmaAwarded. Its amount is the task's karma, plus its bonus if the
    submission came before the bonus closed; for a variable-karma task the appraiser gives
    ``amount`` (domain/ledger.approval_amount). A rejection writes no entry and publishes
    SubmissionRejected. Locks the submission, then the wallet."""
    if decision not in (APPROVE, REJECT):
        raise InvalidDecision()
    if appraiser_scope(principal).empty:
        raise NotAllowed()  # before any lock: only an appraiser waits on a submission's row
    row = _locked_submission(submission_id)
    task = _task(row.task_id)
    if task is None:
        raise TaskNotAvailable()
    require(principal, "contributions.appraise", resource=_Appraised(ig_id=task.ig_id))
    appraiser_id = principal.user_id
    states = {"state": row.status, "generation": row.award_generation, "expected_generation": expected_generation}

    if decision == REJECT:
        if amount is not None:
            raise InvalidAmount("A rejection awards nothing: leave the amount out.")
        result = rules.reject(**states, appraiser_id=appraiser_id, owner_id=row.user_id)
        if not result.changed:
            return _appraisal(row, None, created=False)
        _not_decided_by_the_bot(row)
        row.status = result.status.value
        row.appraiser_approved, row.appraiser_approved_by = False, appraiser_id
        row.updated_by, row.updated_at = appraiser_id, clock.now()
        row.save(update_fields=["status", "appraiser_approved", "appraiser_approved_by", "updated_by", "updated_at"])
        outbox.publish(
            SubmissionRejected(
                aggregate_type="submission", aggregate_id=row.id, user_id=row.user_id, task_id=row.task_id
            )
        )
        return _appraisal(row, None, created=True)

    result = rules.approve(**states, appraiser_id=appraiser_id, owner_id=row.user_id)
    if not result.changed:
        return _appraisal(row, _award_entry(row), created=False)
    _not_decided_by_the_bot(row)
    award = approval_amount(
        karma=task.karma,
        variable=task.variable_karma,
        bonus_karma=task.bonus_karma,
        bonus_until=task.bonus_time,
        submitted_at=row.created_at,
        chosen=amount,
    )
    wallet = _locked_wallet(row.user_id)
    now = clock.now()
    entry = LedgerEntryRow(
        entry_uuid=uuid7_str(),
        user_id=row.user_id,
        submission_id=row.id,
        entry_type=EntryType.AWARD.value,
        amount=award,
        source=row.source,
        source_ref=award_key(row.source_ref, result.generation),
        period=clock.period_key(now),
        org_id=task.org_id,
        ig_id=task.ig_id,
        created_by=appraiser_id,
        created_at=now,
    )
    try:
        with transaction.atomic():  # a savepoint, so the key's holder is refused cleanly
            entry.save()
    except IntegrityError:
        # Only a system award can hold this key: award_direct took it after record_submission.
        raise SourceRefTaken("Another ledger entry holds this submission's award key.") from None
    _move_balance(wallet, award, now)
    row.status, row.award_generation, row.karma = result.status.value, result.generation, award
    row.appraiser_approved, row.appraiser_approved_by = True, appraiser_id
    row.updated_by, row.updated_at = appraiser_id, now
    row.save(
        update_fields=[
            "status",
            "award_generation",
            "karma",
            "appraiser_approved",
            "appraiser_approved_by",
            "updated_by",
            "updated_at",
        ]
    )
    outbox.publish(
        SubmissionApproved(
            aggregate_type="submission",
            aggregate_id=row.id,
            user_id=row.user_id,
            task_id=row.task_id,
            generation=result.generation,
            amount=award,
        )
    )
    outbox.publish(KarmaAwarded(**_entry_facts(entry), submission_id=row.id))
    return _appraisal(row, entry, created=True)


@command(owner=OWNER)
def reverse_award(*, principal: Principal, entry_id: str, reason: str) -> ReversalResult:
    """An admin reverses an award or an adjustment, ``entry_id`` being its entry_uuid.

    Appends a reversal entry keyed reversal:<entry number>, at most one per entry, which takes the
    amount back from the wallet even if that leaves it below zero. It carries the reversed entry's
    period and attribution, so that period's total nets to zero. An award's submission becomes
    ``reversed``, open to a re-award, unless the bot has reversed it already. Nobody reverses an
    entry on their own account. Publishes KarmaReversed. Locks the submission, then the wallet, then
    reads the ledger under them."""
    require(principal, "contributions.reverse")
    reason = _reason(reason, required=True)
    entry = LedgerEntryRow.objects.filter(entry_uuid=entry_id).first() if isinstance(entry_id, str) else None
    if entry is None:
        raise EntryNotFound()
    row = None
    if entry.submission_id is not None:
        row = KarmaActivityLogRow.objects.select_for_update().filter(id=entry.submission_id).first()
    wallet = _locked_wallet(entry.user_id)
    if wallet.user_id == principal.user_id:
        # Reversing a negative adjustment of one's own would be the self-adjustment adjust refuses.
        raise SelfAdjustmentNotAllowed()
    # A locking read, so a reversal another admin committed while this one waited for the locks is
    # seen at any isolation level, not only READ COMMITTED (ADR-041).
    reversed_by = LedgerEntryRow.objects.select_for_update().filter(reverses_entry_id=entry.id).values_list("id")
    amount = reversal_amount(entry_type=entry.entry_type, amount=entry.amount, already_reversed=reversed_by.exists())
    if row is not None and entry.entry_type == EntryType.AWARD.value:
        result = rules.reverse(
            state=row.status,
            generation=row.award_generation,
            entry_generation=generation_of(entry.source_ref, row.source_ref),
        )
        if row.appraiser_approved is not True:
            # The bot's reversal sets appraiser_approved to NULL and takes the karma back itself.
            raise InvalidTransition("The Discord bot has already reversed this award.")
    else:
        result = None

    now = clock.now()
    reversal = LedgerEntryRow(
        entry_uuid=uuid7_str(),
        user_id=entry.user_id,
        submission_id=entry.submission_id,
        entry_type=EntryType.REVERSAL.value,
        amount=amount,
        source=REVERSAL_PREFIX,
        source_ref=reversal_key(entry.id),
        reverses_entry_id=entry.id,
        period=entry.period,
        org_id=entry.org_id,
        ig_id=entry.ig_id,
        reason=reason,
        created_by=principal.user_id,
        created_at=now,
    )
    reversal.save()
    _move_balance(wallet, amount, now)
    if result is not None:
        row.status, row.karma = result.status.value, 0
        row.appraiser_approved, row.appraiser_approved_by = None, None
        row.updated_by, row.updated_at = principal.user_id, now
        row.save(
            update_fields=["status", "karma", "appraiser_approved", "appraiser_approved_by", "updated_by", "updated_at"]
        )
    outbox.publish(
        KarmaReversed(**_entry_facts(reversal), reversed_entry_id=entry.entry_uuid, submission_id=entry.submission_id)
    )
    return ReversalResult(entry_id=reversal.entry_uuid, reversed_entry_id=entry.entry_uuid, amount=amount)


def _direct_ref(source: str, source_ref: str) -> None:
    """A system award's key: a direct_key, "<kind>:<ref>[:<ref>...]", such as "voucher:<id>" or the
    legacy "kal:<karma_activity_log id>" (issue 0095). Never under the reversal source."""
    if source == REVERSAL_PREFIX:
        raise InvalidSourceRef(f"The source {REVERSAL_PREFIX!r} is kept for reversals.")
    kind, _, rest = source_ref.partition(":") if isinstance(source_ref, str) else ("", "", "")
    if not rest or direct_key(kind, *rest.split(":")) != source_ref:
        raise InvalidSourceRef('A system award\'s reference is "<kind>:<ref>", for example "voucher:<id>".')


PENALTY_SOURCE = "penalty"
ADJUSTMENT_SOURCE = "adjustment"


def _held(source: str, source_ref: str) -> LedgerEntryRow | None:
    """The entry that holds a key, read with a lock: the latest committed row at any isolation level."""
    return LedgerEntryRow.objects.select_for_update().filter(source=source, source_ref=source_ref).first()


def _append_once(
    *,
    source: str,
    source_ref: str,
    user_id: str,
    entry_type: EntryType,
    amount: int,
    reason: str | None,
    actor_id: str | None,
    event: Callable[..., IntegrationEvent],
    within_balance: Callable[[int], int] | None = None,
    not_for: str | None = None,
    submission_id: str | None = None,
    org_id: str | None = None,
    ig_id: str | None = None,
) -> EntryResult:
    """Append one entry outside the submission flow, idempotent on (source, source_ref), and publish
    ``event`` for it. ``amount`` is the entry's signed amount; ``within_balance(balance)``, if given,
    checks it against the balance read under the wallet lock, after a replay has been answered.
    An entry for ``not_for``'s own wallet is refused (SelfAdjustmentNotAllowed). ``submission_id``,
    ``org_id`` and ``ig_id`` are the entry's: a legacy row's award names its row (issue 0095).

    Locks the wallet, then reads the ledger under it. A replay is the same member, type and amount
    under the key, naming the same submission; any other use of the key is refused (SourceRefTaken)."""
    wallet = _locked_wallet(user_id)
    user_id = wallet.user_id  # the stored spelling (_locked_wallet)
    if not_for is not None and user_id == not_for:
        raise SelfAdjustmentNotAllowed()
    # A locking read: entries for one member queue on their wallet, and each sees the one before.
    existing = _held(source, source_ref)
    if existing is not None:
        return _replayed_entry(existing, user_id, entry_type, amount, submission_id)
    if within_balance is not None:
        within_balance(wallet.karma)

    now = clock.now()
    entry = LedgerEntryRow(
        entry_uuid=uuid7_str(),
        user_id=user_id,
        submission_id=submission_id,
        entry_type=entry_type.value,
        amount=amount,
        source=source,
        source_ref=source_ref,
        period=clock.period_key(now),
        org_id=org_id,
        ig_id=ig_id,
        reason=reason,
        created_by=actor_id,
        created_at=now,
    )
    try:
        with transaction.atomic():  # a savepoint, so the transaction survives a lost race
            entry.save()
    except IntegrityError:
        # The same key for another member: their wallet lock didn't queue this entry behind theirs.
        existing = _held(source, source_ref)
        if existing is None:
            raise
        return _replayed_entry(existing, user_id, entry_type, amount, submission_id)
    _move_balance(wallet, amount, now)
    outbox.publish(event(**_entry_facts(entry)))
    return EntryResult(entry_id=entry.entry_uuid, amount=amount, created=True)


def _replayed_entry(
    existing: LedgerEntryRow, user_id: str, entry_type: EntryType, amount: int, submission_id: str | None = None
) -> EntryResult:
    """The same entry again returns it; any other use of its key is refused."""
    same = (existing.user_id, existing.entry_type, existing.amount, existing.submission_id)
    if same != (user_id, entry_type.value, amount, submission_id):
        raise SourceRefTaken()
    return EntryResult(entry_id=existing.entry_uuid, amount=existing.amount, created=False)


@command(owner=OWNER)
def award_direct(*, source: str, source_ref: str, user_id: str, amount: int, reason: str | None = None) -> EntryResult:
    """A system award with no submission: a voucher, a learning-circle meeting, an intern's work.

    Idempotent on (source, source_ref): the same award again returns its entry with
    ``created=False``, and a key another award holds is refused (SourceRefTaken). Publishes
    KarmaAwarded."""
    check_source(source)
    _direct_ref(source, source_ref)
    amount = award_amount(amount)
    reason = _reason(reason, required=False)
    return _append_once(
        source=source,
        source_ref=source_ref,
        user_id=user_id,
        entry_type=EntryType.AWARD,
        amount=amount,
        reason=reason,
        actor_id=None,
        event=_award_event,
    )


def _award_event(**facts) -> KarmaAwarded:
    return KarmaAwarded(**facts, submission_id=None)


@command(owner=OWNER)
def penalize(*, principal: Principal, user_id: str, amount: int, reason: str, source_ref: str) -> EntryResult:
    """A Discord Moderator or an admin takes ``amount`` karma from a member, as a negative
    ``penalty`` entry that may take the balance below zero (ADR-004). A penalty is never reversed:
    another admin corrects a wrong one with adjust.

    ``source_ref`` is the caller's key for this penalty, "<kind>:<ref>[:<ref>...]" (keys.direct_key),
    such as "discord:<message id>:<member id>": the same penalty again returns its entry. Publishes
    KarmaPenalized."""
    require(principal, "contributions.penalize")
    _direct_ref(PENALTY_SOURCE, source_ref)
    amount = penalty_amount(amount)
    reason = _reason(reason, required=True)
    return _append_once(
        source=PENALTY_SOURCE,
        source_ref=source_ref,
        user_id=user_id,
        entry_type=EntryType.PENALTY,
        amount=amount,
        reason=reason,
        actor_id=principal.user_id,
        event=KarmaPenalized,
    )


@command(owner=OWNER)
def adjust(*, principal: Principal, user_id: str, delta: int, reason: str, source_ref: str) -> EntryResult:
    """An admin corrects a member's balance by ``delta``, never their own. A negative adjustment
    that would take the balance below zero is refused (AdjustmentBelowZero); only penalties and
    reversals go below zero.

    ``source_ref`` is the caller's key for this correction, "<kind>:<ref>[:<ref>...]"
    (keys.direct_key), such as "admin:<request id>": the same correction again returns its entry.
    Publishes KarmaAdjusted."""
    require(principal, "contributions.adjust")
    _direct_ref(ADJUSTMENT_SOURCE, source_ref)
    delta = adjustment_delta(delta)
    reason = _reason(reason, required=True)
    return _append_once(
        source=ADJUSTMENT_SOURCE,
        source_ref=source_ref,
        user_id=user_id,
        entry_type=EntryType.ADJUSTMENT,
        amount=delta,
        reason=reason,
        actor_id=principal.user_id,
        event=KarmaAdjusted,
        within_balance=lambda balance: adjustment_amount(balance=balance, delta=delta),
        not_for=principal.user_id,  # compared with the wallet's stored id, under its lock
    )
