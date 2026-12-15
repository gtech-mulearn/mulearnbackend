"""Every DTO and every versioned event of this module is defined here.

A leaf: it imports only the standard library, building_blocks.messaging.events and domain/values.py."""

from dataclasses import dataclass
from datetime import datetime

from building_blocks.messaging.events import IntegrationEvent


@dataclass(frozen=True)
class BalanceDTO:
    """A user's karma, from wallet.karma. A user with no wallet has 0, updated never (None)."""

    user_id: str
    karma: int
    updated_at: datetime | None


@dataclass(frozen=True)
class EntryDTO:
    """One ledger entry. ``entry_uuid`` is its public reference; the row's number never leaves the module."""

    entry_uuid: str
    entry_type: str
    amount: int
    period: str
    submission_id: str | None
    reason: str | None
    created_at: datetime


@dataclass(frozen=True)
class EntryPage:
    """Newest first. ``next_cursor`` is the last entry's entry_uuid, or None on the last page."""

    entries: tuple[EntryDTO, ...]
    next_cursor: str | None


@dataclass(frozen=True)
class QueueItemDTO:
    """A submission waiting for an appraiser. Approving it names ``award_generation + 1``."""

    submission_id: str
    user_id: str
    task_id: str
    status: str
    award_generation: int
    created_at: datetime


@dataclass(frozen=True)
class QueuePage:
    """Oldest first. ``next_cursor`` is the last item's submission_id, or None on the last page."""

    items: tuple[QueueItemDTO, ...]
    next_cursor: str | None


@dataclass(frozen=True)
class SubmissionResult:
    """A submission after a command. ``created`` is False for a replay, which wrote and published
    nothing (docs/architecture/04-module-rules.md): record_submission found the submission already
    recorded, or a decision had already taken effect."""

    submission_id: str
    status: str
    award_generation: int
    created: bool


@dataclass(frozen=True)
class AwardResult:
    """A submission after an appraisal. An approval that ``created`` an award names its entry and
    amount; a rejection, and a replay (``created`` False), name none."""

    submission_id: str
    status: str
    award_generation: int
    entry_id: str | None
    amount: int
    created: bool


@dataclass(frozen=True)
class ReversalResult:
    """The reversal entry ``entry_id`` that cancels ``reversed_entry_id``; ``amount`` is negative for
    an award's reversal."""

    entry_id: str
    reversed_entry_id: str
    amount: int


@dataclass(frozen=True)
class EntryResult:
    """A ledger entry a command wrote, or found for its key (``created`` False)."""

    entry_id: str
    amount: int
    created: bool


@dataclass(frozen=True)
class TaskDTO:
    """A task that takes submissions, with what deciding its award needs: its karma, its bonus for a
    submission before ``bonus_time``, whether the appraiser chooses the karma, and its attribution."""

    task_id: str
    hashtag: str
    karma: int | None
    bonus_karma: int | None
    bonus_time: datetime | None
    variable_karma: bool
    ig_id: str | None
    org_id: str | None


@dataclass(frozen=True)
class SubmissionStatusDTO:
    """A submission's state. ``status`` is None until the row is classified (issue 0093)."""

    submission_id: str
    status: str | None
    award_generation: int


# Events, version 1. The subject is "submission:<submission id>".


@dataclass(frozen=True)
class SubmissionRecorded(IntegrationEvent):
    """A member recorded a submission of a task. ``channel`` is the submission's source (discord,
    app, web, ...): "source" is the envelope's own attribute."""

    EVENT_TYPE = "contributions.submission_recorded"
    VERSION = 1
    PRODUCER = "contributions"

    user_id: str
    task_id: str
    channel: str


@dataclass(frozen=True)
class SubmissionPeerApproved(IntegrationEvent):
    """A peer approved a submission: advice for its appraiser, which awards nothing."""

    EVENT_TYPE = "contributions.submission_peer_approved"
    VERSION = 1
    PRODUCER = "contributions"

    user_id: str
    task_id: str
    approver_id: str


@dataclass(frozen=True)
class SubmissionApproved(IntegrationEvent):
    """An appraiser approved a submission, awarding ``amount`` as its ``generation``-th award."""

    EVENT_TYPE = "contributions.submission_approved"
    VERSION = 1
    PRODUCER = "contributions"

    user_id: str
    task_id: str
    generation: int
    amount: int


@dataclass(frozen=True)
class SubmissionRejected(IntegrationEvent):
    """An appraiser rejected a submission. A rejection is final and awards nothing."""

    EVENT_TYPE = "contributions.submission_rejected"
    VERSION = 1
    PRODUCER = "contributions"

    user_id: str
    task_id: str


# Ledger events: one per entry, whose entry_uuid is ``entry_id`` and the subject
# "karma_entry:<entry_id>". ``period`` is the entry's IST month, and ``org_id`` and ``ig_id`` its
# attribution (docs/architecture/05-events-and-background-work.md). Consumers recompute from the
# ledger, keyed by entry_id.


@dataclass(frozen=True)
class KarmaAwarded(IntegrationEvent):
    """``amount`` karma was added to a member's balance, for a submission or a system award."""

    EVENT_TYPE = "contributions.karma_awarded"
    VERSION = 1
    PRODUCER = "contributions"

    user_id: str
    amount: int
    entry_id: str
    period: str
    org_id: str | None
    ig_id: str | None
    submission_id: str | None


@dataclass(frozen=True)
class KarmaReversed(IntegrationEvent):
    """An award or adjustment was reversed: ``amount`` (negative for an award) changed the balance."""

    EVENT_TYPE = "contributions.karma_reversed"
    VERSION = 1
    PRODUCER = "contributions"

    user_id: str
    amount: int
    entry_id: str
    period: str
    org_id: str | None
    ig_id: str | None
    reversed_entry_id: str
    submission_id: str | None


@dataclass(frozen=True)
class KarmaPenalized(IntegrationEvent):
    """A moderator or an admin took ``-amount`` karma from a member (``amount`` is negative)."""

    EVENT_TYPE = "contributions.karma_penalized"
    VERSION = 1
    PRODUCER = "contributions"

    user_id: str
    amount: int
    entry_id: str
    period: str
    org_id: str | None
    ig_id: str | None


@dataclass(frozen=True)
class KarmaAdjusted(IntegrationEvent):
    """An admin corrected a member's balance by ``amount``, up or down."""

    EVENT_TYPE = "contributions.karma_adjusted"
    VERSION = 1
    PRODUCER = "contributions"

    user_id: str
    amount: int
    entry_id: str
    period: str
    org_id: str | None
    ig_id: str | None
