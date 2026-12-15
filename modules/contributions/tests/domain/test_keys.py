"""Ledger keys (issue 0082). No database."""

import pytest

from modules.contributions.domain.errors import InvalidSourceRef
from modules.contributions.domain.keys import (
    MAX_KEY_LENGTH,
    MAX_SUBMISSION_REF_LENGTH,
    award_key,
    check_submission_ref,
    direct_key,
    discord_ref,
    generation_of,
    is_snowflake,
    reversal_key,
)

REF = "discord:1187423351"


def test_the_first_award_reuses_the_submission_reference():
    assert award_key(REF, 1) == REF


@pytest.mark.parametrize(("generation", "key"), [(2, f"{REF}#2"), (3, f"{REF}#3"), (12, f"{REF}#12")])
def test_a_re_award_is_keyed_with_its_generation(generation, key):
    assert award_key(REF, generation) == key


@pytest.mark.parametrize("generation", [1, 2, 9, 10, 4_294_967_296])
def test_the_generation_of_an_award_key(generation):
    assert generation_of(award_key(REF, generation), REF) == generation


@pytest.mark.parametrize(
    "key",
    [
        f"{REF}#1",  # generation 1 has no suffix
        f"{REF}#02",
        f"{REF}#",
        f"{REF}#x",
        f"{REF}#²",  # a digit to str.isdigit, not to the key
        f"{REF}x",
        "discord:999",
        f"{REF}#2#3",
    ],
)
def test_a_key_that_isnt_an_award_of_the_reference(key):
    with pytest.raises(ValueError):
        generation_of(key, REF)


@pytest.mark.parametrize("generation", [0, -1, True, 1.0, "2", None])
def test_an_award_generation_is_an_int_of_at_least_1(generation):
    with pytest.raises(ValueError):
        award_key(REF, generation)


def test_a_reference_with_a_generation_mark_never_makes_an_award_key():
    # "discord:1#2" would be the key of discord:1's second award.
    with pytest.raises(InvalidSourceRef):
        award_key("discord:1#2", 1)


def test_the_longest_reference_still_takes_a_ten_digit_generation():
    ref = "app:" + "a" * (MAX_SUBMISSION_REF_LENGTH - len("app:"))

    assert len(award_key(ref, 9_999_999_999)) == MAX_KEY_LENGTH


def test_an_award_key_never_outgrows_the_column():
    with pytest.raises(InvalidSourceRef):
        award_key("app:" + "a" * (MAX_KEY_LENGTH - len("app:")), 2)


def test_a_reversal_is_keyed_by_the_entry_it_reverses():
    assert reversal_key(5) == "reversal:5"


@pytest.mark.parametrize("entry_id", [0, -3, True, "5", None])
def test_a_reversal_needs_an_entry_id(entry_id):
    with pytest.raises(ValueError):
        reversal_key(entry_id)


def test_a_direct_key_joins_its_kind_and_references():
    assert direct_key("kal", "0193a1c2-7d4e") == "kal:0193a1c2-7d4e"
    assert direct_key("lc", "meeting", "0193a1c2") == "lc:meeting:0193a1c2"


@pytest.mark.parametrize(
    ("kind", "refs"),
    [
        ("reversal", ("5",)),  # reversal keys come from reversal_key only
        ("Kal", ("1",)),
        ("", ("1",)),
        ("lc:meeting", ("1",)),
        ("kal", ()),
        ("kal", ("",)),
        ("kal", ("a b",)),
        ("kal", ("a:b",)),
        ("kal", ("a#2",)),
        ("kal", ("é",)),
        ("kal", ("a" * MAX_KEY_LENGTH,)),
    ],
)
def test_an_invalid_direct_key_is_refused(kind, refs):
    with pytest.raises(InvalidSourceRef):
        direct_key(kind, *refs)


@pytest.mark.parametrize(("source", "ref"), [("discord", REF), ("app", "app:0193a1c2-7d4e-7c2a-9d1e-3f4a5b6c7d8e")])
def test_a_valid_submission_reference(source, ref):
    check_submission_ref(source, ref)


def test_a_submission_reference_may_use_its_full_length():
    check_submission_ref("app", "app:" + "a" * (MAX_SUBMISSION_REF_LENGTH - len("app:")))


@pytest.mark.parametrize(
    ("source", "ref"),
    [
        ("discord", "app:1"),  # another source's prefix
        ("discord", "1187423351"),
        ("discord", "discord:"),
        ("discord", "discord:1#2"),
        ("discord", "discord:1 2"),
        ("discord", "discord:é"),
        ("discord", ""),
        ("discord", None),
        ("app", "app:" + "a" * (MAX_SUBMISSION_REF_LENGTH - len("app:") + 1)),
        ("Discord", "Discord:1"),
        ("", ":1"),
        ("d" * 33, "d" * 33 + ":1"),
    ],
)
def test_an_invalid_submission_reference_is_refused(source, ref):
    with pytest.raises(InvalidSourceRef):
        check_submission_ref(source, ref)


# A Discord submission's reference (decision of 2026-12-15)

TASK = "0193a1c2-7d4e-7a51-9c1f-3b2d1e0f4a5b"


def test_a_discord_reference_names_its_message_and_task():
    assert discord_ref("1187423351283728434", TASK) == f"discord:1187423351283728434:{TASK}"


def test_two_tasks_of_one_message_are_two_references():
    assert discord_ref("1187423351283728434", TASK) != discord_ref("1187423351283728434", "another-task")


@pytest.mark.parametrize("message_id", ["0", "0123", "１２３", "1" * 21, "fl-1187423351283728434", "", None, 7])
def test_a_discord_reference_needs_a_snowflake(message_id):
    assert not is_snowflake(message_id)
    with pytest.raises(InvalidSourceRef, match="snowflake"):
        discord_ref(message_id, TASK)


@pytest.mark.parametrize("task_id", ["a#b", "a:b", "a b", "é", "", None])
def test_a_discord_reference_needs_a_task_id_that_can_make_a_key(task_id):
    with pytest.raises(InvalidSourceRef):
        discord_ref("1187423351283728434", task_id)


def test_a_discord_reference_leaves_room_for_its_re_award_suffix():
    with pytest.raises(InvalidSourceRef, match="longer than 180"):
        discord_ref("18446744073709551615", "t" * 152)  # "discord:" + 20 + ":" + 152 = 181
