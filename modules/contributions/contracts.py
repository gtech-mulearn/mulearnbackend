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
