"""The ledger's balance rules and the module's error codes (issue 0082). No database."""

import pytest

from building_blocks.errors import registry
from modules.contributions.domain import errors
from modules.contributions.domain.errors import AdjustmentBelowZero, AlreadyReversed, InvalidAmount, NotReversible
from modules.contributions.domain.ledger import (
    MAX_AMOUNT,
    EntryType,
    adjustment_amount,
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
