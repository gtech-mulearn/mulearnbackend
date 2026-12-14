import pytest
from django.core.exceptions import ImproperlyConfigured

from mulearnbackend.celery_schedules import parse_selection, select_schedules

SCHEDULE = {
    "intern-daily-status-cron": {"task": "a"},
    "refresh-leaderboards-cron": {"task": "b"},
    "push-dispatch-due-campaigns": {"task": "c"},
}


@pytest.mark.parametrize("selection", ["all", "ALL", " All ", "", "   ", "all,", "all,all", "all, ALL", ",", " , ,"])
def test_all_or_empty_returns_every_entry(selection):
    assert select_schedules(SCHEDULE, selection) == SCHEDULE


def test_all_returns_a_new_dictionary():
    chosen = select_schedules(SCHEDULE, "all")
    assert chosen is not SCHEDULE


@pytest.mark.parametrize("selection", ["none", "NONE", " None ", "none,", "none,none", ",None,"])
def test_none_returns_no_entries(selection):
    assert select_schedules(SCHEDULE, selection) == {}


def test_a_list_returns_exactly_those_entries():
    chosen = select_schedules(
        SCHEDULE, " refresh-leaderboards-cron , intern-daily-status-cron,,intern-daily-status-cron, "
    )
    assert chosen == {
        "refresh-leaderboards-cron": SCHEDULE["refresh-leaderboards-cron"],
        "intern-daily-status-cron": SCHEDULE["intern-daily-status-cron"],
    }


def test_unknown_names_raise_naming_each_one():
    with pytest.raises(ImproperlyConfigured) as error:
        select_schedules(SCHEDULE, "intern-daily-status-cron, typo-cron, other-typo")
    message = str(error.value)
    assert "typo-cron" in message
    assert "other-typo" in message


@pytest.mark.parametrize(
    ("selection", "message"),
    [
        ("all, intern-daily-status-cron", "all must be used on its own, not with intern-daily-status-cron."),
        ("none,intern-daily-status-cron,", "none must be used on its own, not with intern-daily-status-cron."),
        (
            "ALL,refresh-leaderboards-cron,typo",
            "all must be used on its own, not with refresh-leaderboards-cron, typo.",
        ),
        ("all,none", "all and none can't be used together"),
        ("none, All, intern-daily-status-cron", "none and all can't be used together"),
    ],
)
def test_all_or_none_combined_with_anything_else_raises_naming_the_conflict(selection, message):
    with pytest.raises(ImproperlyConfigured) as error:
        select_schedules(SCHEDULE, selection)

    assert message in str(error.value)


def test_schedule_names_keep_their_case():
    with pytest.raises(ImproperlyConfigured) as error:
        select_schedules(SCHEDULE, "Intern-Daily-Status-Cron")

    assert "unknown schedules: Intern-Daily-Status-Cron." in str(error.value)


def test_the_parsed_selection_drops_spaces_empty_items_and_repeats():
    assert parse_selection(" b , a,,b, ALL, all ,") == ["b", "a", "all"]
