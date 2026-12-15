"""The ledger's balance rules (ADR-004): the amount each kind of entry adds to a balance.

- An award adds its task's karma, more than zero: the task's karma, plus its bonus for a submission
  made before the bonus closed, or the amount the appraiser chooses for a variable-karma task.
- A reversal cancels one award or adjustment exactly, at most once.
- Only a penalty takes a balance below zero. Penalties and reversals are never refused because of
  the balance.
- A negative adjustment that would take a balance below zero is refused.

Framework-free: a command passes the balance it read under the wallet lock and appends the entry
with the amount returned here.
"""

from datetime import datetime
from enum import Enum

from modules.contributions.domain.errors import AdjustmentBelowZero, AlreadyReversed, InvalidAmount, NotReversible

MAX_AMOUNT = 2**31 - 1  # karma_ledger_entry.amount is a signed INT


class EntryType(str, Enum):
    """karma_ledger_entry.entry_type. The values are the database's (tests check they match)."""

    AWARD = "award"
    REVERSAL = "reversal"
    PENALTY = "penalty"
    ADJUSTMENT = "adjustment"
    OPENING = "opening"


REVERSIBLE = frozenset({EntryType.AWARD, EntryType.ADJUSTMENT})


def _whole(amount: int) -> int:
    if isinstance(amount, bool) or not isinstance(amount, int) or abs(amount) > MAX_AMOUNT:
        raise InvalidAmount(f"The amount must be a whole number of at most {MAX_AMOUNT}.")
    return amount


def _positive(amount: int) -> int:
    if _whole(amount) <= 0:
        raise InvalidAmount()
    return amount


def award_amount(karma: int) -> int:
    """An award's amount: its task's karma, which must be above zero."""
    return _positive(karma)


def approval_amount(
    *,
    karma: int | None,
    variable: bool,
    bonus_karma: int | None,
    bonus_until: datetime | None,
    submitted_at: datetime,
    chosen: int | None,
) -> int:
    """What approving a submission of a task awards, as the Discord bot computes it.

    A variable-karma task's appraiser chooses the amount, and must. Any other task awards its
    karma, plus its bonus karma when the submission was made before the bonus closed; no amount may
    be chosen for it. Either way the award must be above zero."""
    if variable:
        if chosen is None:
            raise InvalidAmount("This task's karma is chosen by its appraiser: give an amount above zero.")
        return award_amount(chosen)
    if chosen is not None:
        raise InvalidAmount("This task awards a fixed karma: leave the amount out.")
    amount = _whole(karma or 0)
    if bonus_until is not None and submitted_at < bonus_until:
        amount += _whole(bonus_karma or 0)
    return award_amount(amount)


def penalty_amount(amount: int) -> int:
    """A penalty of ``amount`` karma, as a negative entry. It may take the balance below zero."""
    return -_positive(amount)


def adjustment_delta(delta: int) -> int:
    """An adjustment's ``delta``: a whole amount other than zero, before the balance is known."""
    if _whole(delta) == 0:
        raise InvalidAmount("An adjustment must change the balance.")
    return delta


def adjustment_amount(*, balance: int, delta: int) -> int:
    """An adjustment by ``delta``. Refused if it is negative and would take ``balance`` below zero."""
    adjustment_delta(delta)
    if delta < 0 and balance + delta < 0:
        raise AdjustmentBelowZero()
    return delta


def reversal_amount(*, entry_type: EntryType | str, amount: int, already_reversed: bool) -> int:
    """The amount that cancels an award or adjustment of ``amount``. Never refused for the balance."""
    if EntryType(entry_type) not in REVERSIBLE:
        raise NotReversible()
    if already_reversed:
        raise AlreadyReversed()
    return -_whole(amount)
