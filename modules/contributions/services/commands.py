"""The contributions commands (issues 0084 onwards, ADR-004, ADR-018).

Each is a @command: one transaction, which locks the rows it decides on in one order, the
submission row, then the wallet row, then ledger rows, and publishes its event through the outbox
in the same transaction. A command calls require() before it reads anything it would change.

**Replays.** A command repeated after it took effect writes and publishes nothing and returns
``created=False``: record_submission finds the submission its reference already names, and a
decision the state machine (domain/submission.py) says is already made is left as it is.

**The legacy flags stay in step.** Until the legacy readers move, the dashboard and the Discord bot
read a submission's state from peer_approved and appraiser_approved, so a command that changes
``status`` writes them too: a peer approval sets peer_approved TRUE and peer_approved_by.

**What the bot decided.** Until its appraisal switch, the bot approves submissions itself, setting
appraiser_approved but never ``status``, and the classifier (issue 0093) never revisits a row. A
submission whose ``status`` says it waits but whose appraiser_approved is TRUE has been decided by
the bot, so no command decides it again (decision of 2026-12-15).
"""

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import IntegrityError, transaction

from building_blocks import clock
from building_blocks.authz.core import Principal, require
from building_blocks.ids import uuid7_str
from building_blocks.messaging import outbox
from building_blocks.persistence.command import command
from modules.contributions.contracts import SubmissionPeerApproved, SubmissionRecorded, SubmissionResult
from modules.contributions.data.models import KarmaActivityLogRow
from modules.contributions.data.task_snapshot import TaskRow
from modules.contributions.domain import submission as rules
from modules.contributions.domain.errors import (
    InvalidProof,
    InvalidSourceRef,
    InvalidTransition,
    SourceRefTaken,
    SubmissionNotFound,
    TaskNotAvailable,
)
from modules.contributions.domain.keys import DISCORD, check_submission_ref, discord_ref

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
    rows = TaskRow.objects.filter(id=task_id).only("id", "active", "is_deleted")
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
    committed row, which a plain read in a transaction whose snapshot is older doesn't."""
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
    records one: its karma is set when it is approved. Publishes SubmissionRecorded."""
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
        # Another request recorded the reference after the read above: its row is committed, but
        # this transaction's snapshot, taken by that read, can't see it.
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


def _not_decided_by_the_bot(row: KarmaActivityLogRow) -> None:
    """Refuse to change a submission the bot approved after it was classified: its status still
    waits, but its appraiser_approved is TRUE. Checked after the state machine, so its own checks,
    self-approval first, come before this one."""
    if row.status in {status.value for status in rules.PENDING} and row.appraiser_approved is True:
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
