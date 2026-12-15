"""What a karma row written before the ledger is as a submission (issue 0093). No database."""

import itertools

import pytest

from modules.contributions.domain.errors import InvalidSourceRef
from modules.contributions.domain.legacy import Classification, classify, discord_message_id, reference, status
from modules.contributions.domain.submission import Status

ROW_ID = "0193a1c2-7d4e-7a51-9c1f-3b2d1e0f4a5b"
TASK_ID = "4d9e2f1a-6b7c-4d8e-9f0a-1b2c3d4e5f60"
MESSAGE_ID = "1187423351283728434"


@pytest.mark.parametrize("message_id", ["1", MESSAGE_ID, "18446744073709551615"])
def test_a_snowflake_is_a_discord_message(message_id):
    assert discord_message_id(message_id) == message_id


@pytest.mark.parametrize(
    "task_message_id",
    [
        None,
        "",
        "none",  # utils.karma.add_karma
        "AUTO_APPROVED",  # learning circles
        ROW_ID,  # utils.intern_karma: the intern task's id
        "fl-1187423351283728434",  # the bot's retired flagging karma
        "0",
        "0123",  # no leading zero
        " 123",
        "123\n",
        "１２３",  # fullwidth digits, which the column's collation equates with 123
        "1" * 21,  # longer than a 64-bit integer
    ],
)
def test_anything_else_is_not_a_message(task_message_id):
    assert discord_message_id(task_message_id) is None


def test_a_bot_row_is_keyed_by_its_message_and_task():
    assert reference(ROW_ID, MESSAGE_ID, TASK_ID) == ("discord", f"discord:{MESSAGE_ID}:{TASK_ID}")


def test_each_task_of_a_skip_level_message_has_its_own_reference():
    other_task = "5e0f3a2b-7c8d-4e9f-0a1b-2c3d4e5f6071"
    assert reference(ROW_ID, MESSAGE_ID, TASK_ID) != reference("another-row", MESSAGE_ID, other_task)


@pytest.mark.parametrize("task_message_id", [None, "none", "AUTO_APPROVED", ROW_ID])
def test_any_other_row_is_keyed_by_its_own_id(task_message_id):
    # The key issue 0095's add_karma gives the same row in the ledger.
    assert reference(ROW_ID, task_message_id, TASK_ID) == ("legacy", f"kal:{ROW_ID}")


@pytest.mark.parametrize("row_id", ["a#b", "a:b", "a b", "é", ""])
def test_an_id_that_cant_make_a_key_is_refused(row_id):
    with pytest.raises(InvalidSourceRef):
        reference(row_id, None, TASK_ID)


@pytest.mark.parametrize("task_id", ["a#b", "a:b", "a b", "é", ""])
def test_a_bot_rows_task_id_that_cant_make_a_key_is_refused(task_id):
    with pytest.raises(InvalidSourceRef):
        reference(ROW_ID, MESSAGE_ID, task_id)


def test_an_id_too_long_for_a_re_award_suffix_is_refused():
    with pytest.raises(InvalidSourceRef, match="longer than 180"):
        reference("x" * 177, None, TASK_ID)  # "kal:" + 177 = 181


@pytest.mark.parametrize("peer_approved", [None, False, True])
@pytest.mark.parametrize("karma", [0, 1, 200])
def test_an_appraisal_with_karma_is_an_approval(peer_approved, karma):
    assert status(peer_approved=peer_approved, appraiser_approved=True, karma=karma) is Status.APPROVED


@pytest.mark.parametrize("peer_approved", [None, False, True])
def test_a_negative_karma_appraisal_is_the_penalty_and_a_rejection(peer_approved):
    assert status(peer_approved=peer_approved, appraiser_approved=True, karma=-5) is Status.REJECTED


@pytest.mark.parametrize("appraiser_approved", [None, False])
@pytest.mark.parametrize("karma", [-5, 0, 200])
def test_without_an_appraisal_a_peer_approval_is_kept(appraiser_approved, karma):
    assert status(peer_approved=True, appraiser_approved=appraiser_approved, karma=karma) is Status.PEER_APPROVED


@pytest.mark.parametrize(("peer_approved", "appraiser_approved"), itertools.product([None, False], [None, False]))
def test_a_red_flag_or_no_flag_waits_for_an_appraiser(peer_approved, appraiser_approved):
    assert status(peer_approved=peer_approved, appraiser_approved=appraiser_approved, karma=0) is Status.SUBMITTED


def test_only_an_approval_is_an_award():
    flags = {"row_id": ROW_ID, "task_id": TASK_ID}
    approved = classify(task_message_id=MESSAGE_ID, peer_approved=True, appraiser_approved=True, karma=200, **flags)
    penalty = classify(task_message_id="none", peer_approved=None, appraiser_approved=True, karma=-5, **flags)
    waiting = classify(task_message_id=None, peer_approved=True, appraiser_approved=None, karma=0, **flags)

    assert approved == Classification("discord", f"discord:{MESSAGE_ID}:{TASK_ID}", Status.APPROVED, 1)
    assert penalty == Classification("legacy", f"kal:{ROW_ID}", Status.REJECTED, 0)
    assert waiting == Classification("legacy", f"kal:{ROW_ID}", Status.PEER_APPROVED, 0)
