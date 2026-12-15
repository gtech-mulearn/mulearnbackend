"""Every DTO and every versioned event of this module is defined here.

A leaf: it imports only the standard library, building_blocks.messaging.events and domain/values.py."""

from dataclasses import dataclass
from datetime import datetime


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
class SubmissionStatusDTO:
    """A submission's state. ``status`` is None until the row is classified (issue 0093)."""

    submission_id: str
    status: str | None
    award_generation: int
