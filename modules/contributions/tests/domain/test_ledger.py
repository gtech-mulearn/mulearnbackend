"""The ledger's balance rules and the module's error codes (issues 0082 and 0085). No database."""

import datetime

import pytest

from building_blocks.errors import registry
from modules.contributions.domain import errors
from modules.contributions.domain.errors import AdjustmentBelowZero, AlreadyReversed, InvalidAmount, NotReversible
from modules.contributions.domain.ledger import (
    MAX_AMOUNT,
    EntryType,
    adjustment_amount,
    adjustment_delta,
    approval_amount,
    award_amount,
    penalty_amount,
    reversal_amount,
)


def test_an_award_adds_its_karma():
    assert award_amount(200) == 200


@pytest.mark.parametrize("karma", [0, -5, True, 2.5, "200", None, MAX_AMOUNT + 1])
def test_an_award_is_a_whole_amount_above_zero(karma):
    with pytest.raises(InvalidAmount):
        award_amount(karma)


SUBMITTED = datetime.datetime(2026, 12, 1, 9, 0, tzinfo=datetime.timezone.utc)
HOUR = datetime.timedelta(hours=1)


def approval(**task):
    values = {"karma": 200, "variable": False, "bonus_karma": None, "bonus_until": None, "chosen": None}
    return approval_amount(submitted_at=SUBMITTED, **{**values, **task})


def test_an_approval_awards_the_tasks_karma():
    assert approval() == 200


@pytest.mark.parametrize(
    ("bonus_until", "amount"), [(SUBMITTED + HOUR, 250), (SUBMITTED, 200), (SUBMITTED - HOUR, 200)]
)
def test_a_submission_before_the_bonus_closes_earns_the_bonus(bonus_until, amount):
    # The bot's rule: task.bonus_time > submission.created_at.
    assert approval(bonus_karma=50, bonus_until=bonus_until) == amount


def test_a_bonus_without_bonus_karma_adds_nothing():
    assert approval(bonus_until=SUBMITTED + HOUR) == 200


def test_a_variable_karma_task_awards_the_appraisers_amount():
    assert approval(karma=None, variable=True, chosen=75) == 75


@pytest.mark.parametrize("chosen", [None, 0, -5, True])
def test_a_variable_karma_task_needs_an_amount_above_zero(chosen):
    with pytest.raises(InvalidAmount):
        approval(variable=True, chosen=chosen)


def test_a_fixed_karma_task_takes_no_chosen_amount():
    with pytest.raises(InvalidAmount):
        approval(chosen=200)


@pytest.mark.parametrize("karma", [0, None, -10])
def test_an_approval_that_would_award_nothing_is_refused(karma):
    # A legacy approval at karma 0 gets no entry (backfill, issue 0094); a new one is refused.
    with pytest.raises(InvalidAmount):
        approval(karma=karma)


def test_a_penalty_is_a_negative_entry():
    assert penalty_amount(50) == -50


@pytest.mark.parametrize("amount", [0, -50, False])
def test_a_penalty_is_given_as_an_amount_above_zero(amount):
    with pytest.raises(InvalidAmount):
        penalty_amount(amount)


@pytest.mark.parametrize(("balance", "delta"), [(100, -100), (100, 30), (0, 5), (-20, 5)])
def test_an_adjustment_that_stays_at_or_above_zero(balance, delta):
    assert adjustment_amount(balance=balance, delta=delta) == delta


@pytest.mark.parametrize(("balance", "delta"), [(100, -101), (0, -1), (-20, -1)])
def test_a_negative_adjustment_never_goes_below_zero(balance, delta):
    with pytest.raises(AdjustmentBelowZero):
        adjustment_amount(balance=balance, delta=delta)


@pytest.mark.parametrize("delta", [0, True, 1.5, -(MAX_AMOUNT + 1)])
def test_an_adjustment_changes_the_balance_by_a_whole_amount(delta):
    with pytest.raises(InvalidAmount):
        adjustment_amount(balance=100, delta=delta)


@pytest.mark.parametrize(
    ("entry_type", "amount", "reversed_by"),
    [(EntryType.AWARD, 200, -200), ("award", 200, -200), (EntryType.ADJUSTMENT, -50, 50), ("adjustment", 30, -30)],
)
def test_a_reversal_cancels_an_award_or_adjustment_exactly(entry_type, amount, reversed_by):
    assert reversal_amount(entry_type=entry_type, amount=amount, already_reversed=False) == reversed_by


@pytest.mark.parametrize("entry_type", [EntryType.PENALTY, EntryType.OPENING, EntryType.REVERSAL])
def test_only_awards_and_adjustments_are_reversed(entry_type):
    with pytest.raises(NotReversible):
        reversal_amount(entry_type=entry_type, amount=-50, already_reversed=False)


def test_an_entry_is_reversed_at_most_once():
    with pytest.raises(AlreadyReversed):
        reversal_amount(entry_type=EntryType.AWARD, amount=200, already_reversed=True)


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (errors.SelfApprovalNotAllowed, 403),
        (errors.StaleGeneration, 409),
        (errors.InvalidTransition, 409),
        (errors.AlreadyReversed, 409),
        (errors.NotReversible, 422),
        (errors.AdjustmentBelowZero, 422),
        (errors.InvalidAmount, 400),
        (errors.InvalidSourceRef, 400),
    ],
)
def test_each_error_is_registered_under_the_module(error, status):
    assert error.code.startswith("contributions.")
    assert registry()[error.code] is error
    assert error.http_status == status


@pytest.mark.parametrize("delta", [0, True, 2.5, None, MAX_AMOUNT + 1])
def test_an_adjustment_delta_is_a_whole_amount_other_than_zero(delta):
    with pytest.raises(InvalidAmount):
        adjustment_delta(delta)


def test_an_adjustment_delta_is_checked_before_the_balance_is_known():
    assert adjustment_delta(-500) == -500
