"""The rules of a submission's life (ADR-004): who may decide it, what a replay does, and which
generation an award belongs to.

Framework-free and pure. A command (issues 0084 onwards) locks the submission row, passes its
state here, and writes what the returned Decision says; nothing here reads or writes anything.

**States.** A recorded submission is ``submitted``. A peer may approve it (``peer_approved``), which
advises the appraiser and awards nothing. Only an appraiser decides it: ``approved`` awards its
task's karma, ``rejected`` is final. An admin may reverse an award (``reversed``), and an appraiser
may then approve it again: a re-award, the next generation.

**Generations.** A submission's generation counts its awards: 0 until the first approval, n after
the n-th. An appraiser names the generation they mean to decide, ``expected_generation``: the next
one, ``generation + 1``, while the submission waits for a decision or after a reversal, and the
current one once it is approved. A caller who loaded the submission before it moved on names a
generation that no longer matches, and gets StaleGeneration, so a delayed approval can never
re-award after a reversal. Each award is keyed with its generation (keys.award_key).

**Replays.** Repeating a decision that already took effect returns a Decision with
``changed=False``: the command writes nothing and publishes nothing. A reversal is the exception:
reversing an entry twice raises AlreadyReversed, as the reversal key allows one per entry.

**Self-decisions.** Nobody approves, rejects or peer-approves their own submission, whatever their
roles: SelfApprovalNotAllowed, before any other check.

A rejection is final: approving a rejected submission raises InvalidTransition. Generations count
awards, so a rejection leaves the generation where it was, and an approval delayed past a rejection
can't be told apart from a deliberate change of mind. Undoing a rejection would need its own
transition, for example an admin reopening the submission.
"""

from dataclasses import dataclass
from enum import Enum

from modules.contributions.domain.errors import (
    AlreadyReversed,
    InvalidTransition,
    SelfApprovalNotAllowed,
    StaleGeneration,
)


class Status(str, Enum):
    """karma_activity_log.status. The values are the database's (tests/domain checks they match)."""

    SUBMITTED = "submitted"
    PEER_APPROVED = "peer_approved"
    APPROVED = "approved"
    REJECTED = "rejected"
    REVERSED = "reversed"


# Every state change a decision can make. A replay keeps the state, which is not a transition.
TRANSITIONS: dict[Status, frozenset[Status]] = {
    Status.SUBMITTED: frozenset({Status.PEER_APPROVED, Status.APPROVED, Status.REJECTED}),
    Status.PEER_APPROVED: frozenset({Status.APPROVED, Status.REJECTED}),
    Status.APPROVED: frozenset({Status.REVERSED}),
    Status.REVERSED: frozenset({Status.APPROVED}),
    Status.REJECTED: frozenset(),
}

# Waiting for an appraiser's decision.
PENDING = frozenset({Status.SUBMITTED, Status.PEER_APPROVED})
# Never awarded, so at generation 0: a rejection is only reachable from a pending state.
NEVER_AWARDED = PENDING | {Status.REJECTED}


@dataclass(frozen=True)
class Decision:
    """The submission's state after a decision. ``changed`` is False for a replay: write nothing.

    After an approval that changed something, ``generation`` is the new award's generation."""

    status: Status
    generation: int
    changed: bool


def _generation(value: int, minimum: int, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{what} is an int of at least {minimum}, not {value!r}.")
    return value


def _state(state: Status | str, generation: int) -> Status:
    _generation(generation, 0, "A submission's generation")
    status = Status(state)
    if status in NEVER_AWARDED and generation != 0:
        raise ValueError(f"A {status.value} submission has never been awarded, so its generation is 0.")
    if status in (Status.APPROVED, Status.REVERSED) and generation < 1:
        raise ValueError(f"An {status.value} submission has been awarded, so its generation is at least 1.")
    return status


def _not_self(actor_id: str, owner_id: str) -> None:
    if not actor_id or not owner_id:
        raise ValueError("Both the actor's and the owner's user ids are needed.")
    if actor_id == owner_id:
        raise SelfApprovalNotAllowed()


def _next(status: Status, target: Status, generation: int, *, changed: bool = True) -> Decision:
    if changed and target not in TRANSITIONS[status]:  # a guard on this module, not on callers
        raise AssertionError(f"{status.value} -> {target.value} isn't a transition.")
    return Decision(status=target, generation=generation, changed=changed)


def peer_approve(*, state: Status | str, generation: int, approver_id: str, owner_id: str) -> Decision:
    """A peer approves: advice for the appraiser. Only before the appraiser decides."""
    status = _state(state, generation)
    _not_self(approver_id, owner_id)
    if status is Status.SUBMITTED:
        return _next(status, Status.PEER_APPROVED, generation)
    if status is Status.PEER_APPROVED:
        return _next(status, status, generation, changed=False)
    raise InvalidTransition(f"This submission is already {status.value}, so a peer approval no longer applies.")


def approve(
    *, state: Status | str, generation: int, expected_generation: int, appraiser_id: str, owner_id: str
) -> Decision:
    """An appraiser approves ``expected_generation``. A changed Decision awards that generation."""
    status = _state(state, generation)
    _generation(expected_generation, 1, "The generation to decide")
    _not_self(appraiser_id, owner_id)
    if status is Status.APPROVED:
        if expected_generation == generation:
            return _next(status, status, generation, changed=False)
        raise StaleGeneration()
    if expected_generation != generation + 1:
        raise StaleGeneration()
    if status is Status.REJECTED:
        raise InvalidTransition("This submission was rejected. A rejection is final.")
    return _next(status, Status.APPROVED, generation + 1)


def reject(
    *, state: Status | str, generation: int, expected_generation: int, appraiser_id: str, owner_id: str
) -> Decision:
    """An appraiser rejects the pending ``expected_generation``. Nothing is awarded or written to the ledger."""
    status = _state(state, generation)
    _generation(expected_generation, 1, "The generation to decide")
    _not_self(appraiser_id, owner_id)
    if status is Status.APPROVED:
        if expected_generation == generation:
            raise InvalidTransition("This submission is approved. Reverse its award instead.")
        raise StaleGeneration()
    if expected_generation != generation + 1:
        raise StaleGeneration()
    if status is Status.REJECTED:
        return _next(status, status, generation, changed=False)
    if status is Status.REVERSED:
        raise InvalidTransition("This submission's award was reversed. Approve it again or leave it.")
    return _next(status, Status.REJECTED, generation)


def reverse(*, state: Status | str, generation: int, entry_generation: int) -> Decision:
    """An admin reverses the award of ``entry_generation`` (keys.generation_of gives it).

    Only the current award can still be reversed: an earlier one was reversed before its
    submission could be approved again."""
    status = _state(state, generation)
    _generation(entry_generation, 1, "An award's generation")
    if entry_generation > generation:
        raise ValueError(f"Generation {entry_generation} was never awarded: the submission is at {generation}.")
    if entry_generation < generation or status is Status.REVERSED:
        raise AlreadyReversed()
    return _next(status, Status.REVERSED, generation)
