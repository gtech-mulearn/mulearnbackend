"""The only functions other modules may call (keep it under 25 names).

It imports its parameter and return types from contracts.py and never defines them."""

from modules.contributions.selectors.ledger import get_balance, get_balances, ledger_balance, list_entries
from modules.contributions.selectors.submissions import appraisal_queue, submission_status, task_id_for_hashtag
from modules.contributions.services.commands import (
    adjust,
    appraise,
    award_direct,
    peer_approve,
    penalize,
    record_submission,
    reverse_award,
)
from modules.contributions.services.legacy_karma import record_legacy_awards, remove_legacy_awards

__all__ = [
    "adjust",
    "appraisal_queue",
    "appraise",
    "award_direct",
    "get_balance",
    "get_balances",
    "ledger_balance",
    "list_entries",
    "peer_approve",
    "penalize",
    "record_legacy_awards",
    "record_submission",
    "remove_legacy_awards",
    "reverse_award",
    "submission_status",
    "task_id_for_hashtag",
]
