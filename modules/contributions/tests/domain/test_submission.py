"""The submission state machine (issue 0082): every transition, replay and refusal. No database."""

import itertools

import pytest

from modules.contributions.domain.errors import (
    AlreadyReversed,
    InvalidTransition,
    SelfApprovalNotAllowed,
    StaleGeneration,
)
from modules.contributions.domain.submission import (
    TRANSITIONS,
    Decision,
    Status,
    approve,
    peer_approve,
    reject,
    reverse,
)

OWNER, OTHER = "owner-1", "appraiser-1"

SUBMITTED, PEER_APPROVED, APPROVED, REJECTED, REVERSED = (
    Status.SUBMITTED,
    Status.PEER_APPROVED,
    Status.APPROVED,
    Status.REJECTED,
    Status.REVERSED,
)


def decide(fn, state, generation, expected=None, actor=OTHER):
    if fn is peer_approve:
        return peer_approve(state=state, generation=generation, approver_id=actor, owner_id=OWNER)
    return fn(state=state, generation=generation, expected_generation=expected, appraiser_id=actor, owner_id=OWNER)


# peer_approve


def test_a_peer_approves_a_submitted_submission():
    assert decide(peer_approve, SUBMITTED, 0) == Decision(PEER_APPROVED, 0, changed=True)


def test_a_second_peer_approval_changes_nothing():
    assert decide(peer_approve, PEER_APPROVED, 0) == Decision(PEER_APPROVED, 0, changed=False)


@pytest.mark.parametrize(("state", "generation"), [(APPROVED, 1), (REJECTED, 0), (REVERSED, 1)])
def test_a_peer_approval_after_the_decision_is_refused(state, generation):
    with pytest.raises(InvalidTransition):
        decide(peer_approve, state, generation)


# approve


@pytest.mark.parametrize("state", [SUBMITTED, PEER_APPROVED])
def test_approving_a_pending_submission_awards_generation_1(state):
    assert decide(approve, state, 0, expected=1) == Decision(APPROVED, 1, changed=True)


@pytest.mark.parametrize("generation", [1, 2, 7])
def test_approving_again_at_the_current_generation_changes_nothing(generation):
    assert decide(approve, APPROVED, generation, expected=generation) == Decision(APPROVED, generation, changed=False)


@pytest.mark.parametrize("generation", [1, 3])
def test_approving_after_a_reversal_awards_the_next_generation(generation):
    decision = decide(approve, REVERSED, generation, expected=generation + 1)

    assert decision == Decision(APPROVED, generation + 1, changed=True)


def test_an_approval_delayed_past_a_reversal_is_stale():
    # The appraiser loaded the submission while generation 1 was pending; an admin reversed that award since.
    with pytest.raises(StaleGeneration):
        decide(approve, REVERSED, 1, expected=1)


@pytest.mark.parametrize(
    ("state", "generation", "expected"),
    [
        (SUBMITTED, 0, 2),
        (PEER_APPROVED, 0, 2),
        (APPROVED, 2, 1),  # approved, reversed and approved again since
        (APPROVED, 1, 2),
        (REVERSED, 2, 2),
        (REVERSED, 2, 4),
        (REJECTED, 0, 2),
    ],
)
def test_approving_any_other_generation_is_stale(state, generation, expected):
    with pytest.raises(StaleGeneration):
        decide(approve, state, generation, expected=expected)


def test_a_rejection_is_final():
    with pytest.raises(InvalidTransition):
        decide(approve, REJECTED, 0, expected=1)


# reject


@pytest.mark.parametrize("state", [SUBMITTED, PEER_APPROVED])
def test_rejecting_a_pending_submission_awards_nothing(state):
    assert decide(reject, state, 0, expected=1) == Decision(REJECTED, 0, changed=True)


def test_rejecting_again_changes_nothing():
    assert decide(reject, REJECTED, 0, expected=1) == Decision(REJECTED, 0, changed=False)


def test_an_approved_submission_is_reversed_not_rejected():
    with pytest.raises(InvalidTransition):
        decide(reject, APPROVED, 1, expected=1)


def test_a_reversed_submission_is_not_rejected():
    with pytest.raises(InvalidTransition):
        decide(reject, REVERSED, 1, expected=2)


@pytest.mark.parametrize(
    ("state", "generation", "expected"),
    [(SUBMITTED, 0, 2), (REJECTED, 0, 2), (APPROVED, 1, 2), (APPROVED, 2, 1), (REVERSED, 1, 1)],
)
def test_rejecting_any_other_generation_is_stale(state, generation, expected):
    with pytest.raises(StaleGeneration):
        decide(reject, state, generation, expected=expected)


# Self-decisions come first, whatever the state.


@pytest.mark.parametrize("fn", [peer_approve, approve, reject])
@pytest.mark.parametrize(("state", "generation"), [(SUBMITTED, 0), (PEER_APPROVED, 0), (APPROVED, 1), (REVERSED, 1)])
def test_nobody_decides_their_own_submission(fn, state, generation):
    with pytest.raises(SelfApprovalNotAllowed):
        decide(fn, state, generation, expected=generation + 1, actor=OWNER)


@pytest.mark.parametrize("fn", [peer_approve, approve, reject])
def test_a_decision_needs_both_user_ids(fn):
    with pytest.raises(ValueError, match="user ids"):
        decide(fn, SUBMITTED, 0, expected=1, actor="")


@pytest.mark.parametrize("fn", [approve, reject])
@pytest.mark.parametrize("expected", [0, -1, True, "1", None, 1.0])
def test_the_generation_to_decide_is_an_int_of_at_least_1(fn, expected):
    with pytest.raises(ValueError):
        decide(fn, SUBMITTED, 0, expected=expected)


# reverse


@pytest.mark.parametrize("generation", [1, 4])
def test_reversing_the_current_award(generation):
    decision = reverse(state=APPROVED, generation=generation, entry_generation=generation)

    assert decision == Decision(REVERSED, generation, changed=True)


def test_reversing_a_reversed_award_again_is_refused():
    with pytest.raises(AlreadyReversed):
        reverse(state=REVERSED, generation=2, entry_generation=2)


@pytest.mark.parametrize("state", [APPROVED, REVERSED])
def test_an_earlier_generation_was_reversed_already(state):
    with pytest.raises(AlreadyReversed):
        reverse(state=state, generation=3, entry_generation=2)


@pytest.mark.parametrize(
    ("state", "generation", "entry_generation"),
    [(APPROVED, 1, 2), (SUBMITTED, 0, 1), (PEER_APPROVED, 0, 1), (REJECTED, 0, 1)],
)
def test_reversing_a_generation_never_awarded_is_a_bug(state, generation, entry_generation):
    with pytest.raises(ValueError, match="never awarded"):
        reverse(state=state, generation=generation, entry_generation=entry_generation)


@pytest.mark.parametrize("entry_generation", [0, -1, True, "1"])
def test_an_award_generation_is_a_positive_int(entry_generation):
    with pytest.raises(ValueError):
        reverse(state=APPROVED, generation=1, entry_generation=entry_generation)


# The state passed in


def test_a_status_from_the_database_is_accepted_as_a_string():
    assert decide(approve, "submitted", 0, expected=1).status is APPROVED


@pytest.mark.parametrize(
    ("state", "generation"),
    [
        ("SUBMITTED", 0),  # the database's values are lowercase
        ("pending", 0),
        (None, 0),
        (SUBMITTED, 1),
        (PEER_APPROVED, 2),
        (REJECTED, 1),
        (APPROVED, 0),
        (REVERSED, 0),
        (SUBMITTED, -1),
        (SUBMITTED, True),
        (SUBMITTED, "0"),
    ],
)
def test_an_impossible_state_is_a_bug(state, generation):
    with pytest.raises(ValueError):
        decide(approve, state, generation, expected=1)


# The transition table


def valid_states():
    for status in Status:
        for generation in (0, 1, 2):
            if (generation == 0) == (status in (APPROVED, REVERSED)):
                continue
            yield status, generation


def made_transitions():
    """Every state change any decision makes from any valid state, with any generation named."""
    made = set()
    for (status, generation), fn, expected in itertools.product(
        valid_states(), (peer_approve, approve, reject), range(1, 5)
    ):
        try:
            decision = decide(fn, status, generation, expected=expected)
        except (InvalidTransition, StaleGeneration):
            continue
        if decision.changed:
            made.add((status, decision.status))
        else:
            assert decision.status is status and decision.generation == generation
    for status, generation in valid_states():
        try:
            decision = reverse(state=status, generation=generation, entry_generation=max(generation, 1))
        except (AlreadyReversed, ValueError):
            continue
        made.add((status, decision.status))
    return made


def test_the_decisions_make_exactly_the_listed_transitions():
    listed = {(source, target) for source, targets in TRANSITIONS.items() for target in targets}

    assert made_transitions() == listed
