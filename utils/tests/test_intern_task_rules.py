"""Intern task karma rules that need no database: scoring, karma, lateness and weeks."""
import datetime
import itertools
from datetime import date

import pytest

from utils.intern_task_complexity import QUESTIONS, ComplexityError, evaluate, questionnaire
from utils.intern_task_karma import (
    appraise_by, calculate, days_late, ist_date, late_cut, overdue_before, week_of, week_range,
)

UTC = datetime.timezone.utc


def answers(duration=0, size=0, learning=0, clarity=0, dependencies=0, risk=0, testing=0):
    return dict(duration=duration, size=size, learning=learning, clarity=clarity,
                dependencies=dependencies, risk=risk, testing=testing)


# --------------------------------------------------------------- karma

@pytest.mark.parametrize("complexity,rating,expected", [
    ("LOW", "NEEDS_IMPROVEMENT", (25, 22, 19, 12)),
    ("LOW", "GOOD", (50, 45, 37, 25)),
    ("LOW", "EXCELLENT", (60, 54, 45, 30)),
    ("MEDIUM", "NEEDS_IMPROVEMENT", (50, 45, 37, 25)),
    ("MEDIUM", "GOOD", (100, 90, 75, 50)),
    ("MEDIUM", "EXCELLENT", (120, 108, 90, 60)),
    ("HIGH", "NEEDS_IMPROVEMENT", (75, 67, 56, 37)),
    ("HIGH", "GOOD", (150, 135, 112, 75)),
    ("HIGH", "EXCELLENT", (180, 162, 135, 90)),
    ("CRITICAL", "NEEDS_IMPROVEMENT", (125, 112, 94, 62)),
    ("CRITICAL", "GOOD", (250, 225, 187, 125)),
    ("CRITICAL", "EXCELLENT", (300, 270, 225, 150)),
])
def test_every_karma_amount(complexity, rating, expected):
    # Halves go down (112.5 -> 112), everything else to the nearest (18.75 -> 19).
    assert tuple(calculate(complexity, rating, cut) for cut in (0, 10, 25, 50)) == expected


@pytest.mark.parametrize("days,cut", [(0, 0), (1, 10), (2, 10), (3, 25), (7, 25), (8, 50), (400, 50)])
def test_late_cut_bands(days, cut):
    assert late_cut(days, "NOT_ACCEPTED") == cut
    assert late_cut(days, None) == cut
    assert late_cut(days, "ACCEPTED") == 0


# --------------------------------------------------------------- lateness

def test_days_late_counts_from_the_day_after_the_deadline():
    deadline = date(2026, 12, 12)
    assert days_late(deadline, date(2026, 12, 11)) == 0
    assert days_late(deadline, deadline) == 0
    assert days_late(deadline, date(2026, 12, 13)) == 1
    assert days_late(deadline, date(2027, 1, 2)) == 21
    assert days_late(None, deadline) == 0


@pytest.mark.parametrize("spans,expected", [
    ([(date(2026, 12, 13), date(2026, 12, 13))], 2),      # one of the late days
    ([(date(2026, 12, 1), date(2026, 12, 13))], 2),       # starts before the deadline
    ([(date(2026, 12, 14), date(2026, 12, 30))], 1),      # goes on after the submission
    ([(date(2026, 12, 10), date(2026, 12, 20))], 0),      # covers everything
    ([(date(2026, 12, 13), date(2026, 12, 14)), (date(2026, 12, 14), date(2026, 12, 15))], 0),  # overlap counts once
    ([(date(2026, 12, 1), date(2026, 12, 12))], 3),       # ended on the deadline
])
def test_leave_days_are_not_late_days(spans, expected):
    assert days_late(date(2026, 12, 12), date(2026, 12, 15), spans) == expected


# --------------------------------------------------------------- weeks

def test_submission_day_is_the_ist_day():
    # 18:29 UTC is 23:59 IST; 18:30 UTC is already the next day in India.
    assert ist_date(datetime.datetime(2026, 12, 7, 18, 29, 59, tzinfo=UTC)) == date(2026, 12, 7)
    assert ist_date(datetime.datetime(2026, 12, 7, 18, 30, tzinfo=UTC)) == date(2026, 12, 8)
    assert ist_date(datetime.datetime(2026, 12, 31, 20, 0, tzinfo=UTC)) == date(2027, 1, 1)


@pytest.mark.parametrize("day,week", [(1, 1), (7, 1), (8, 2), (14, 2), (15, 3), (21, 3), (22, 4), (28, 4), (29, 5), (31, 5)])
def test_week_of(day, week):
    assert week_of(date(2026, 12, day)) == (2026, 12, week)


def test_week_five_ends_with_the_month():
    assert week_range(2026, 12, 5) == (date(2026, 12, 29), date(2026, 12, 31))
    assert week_range(2026, 11, 5) == (date(2026, 11, 29), date(2026, 11, 30))
    assert week_range(2028, 2, 5) == (date(2028, 2, 29), date(2028, 2, 29))
    assert week_range(2027, 2, 5) is None
    assert appraise_by(2026, 12, 5) == date(2027, 1, 3)


def test_overdue_cutoff_agrees_with_the_appraise_by_date():
    # For every pair of days: before the cut-off exactly when the target date has passed.
    start = date(2027, 1, 20)
    for offset in range(75):
        today = start + datetime.timedelta(days=offset)
        cutoff = overdue_before(today)
        for back in range(45):
            day = today - datetime.timedelta(days=back)
            midday = datetime.datetime(day.year, day.month, day.day, 6, tzinfo=UTC)
            assert (midday < cutoff) == (today > appraise_by(*week_of(day))), (today, day)


# --------------------------------------------------------------- questionnaire

def test_every_answer_set_gets_a_level_its_duration_allows():
    ranges = [range(len(question["options"])) for question in QUESTIONS]
    for points in itertools.product(*ranges):
        result = evaluate(dict(zip([q["key"] for q in QUESTIONS], points)))
        level, score = result["complexity"], sum(points)
        expected = "LOW" if score <= 3 else "MEDIUM" if score <= 7 else "HIGH" if score <= 11 else "CRITICAL"
        if points[0] == 0 and expected in ("HIGH", "CRITICAL"):
            expected = "MEDIUM"
        if points[0] == 3 and expected == "LOW":
            expected = "MEDIUM"
        assert (level, result["complexity_score"]) == (expected, score)


def test_login_page_example_is_high():
    result = evaluate(answers(2, 1, 1, 1, 1, 2, 1))
    assert (result["complexity_score"], result["suggested_complexity"]) == (9, "HIGH")


def test_override_is_one_level_with_a_reason():
    login = answers(2, 1, 1, 1, 1, 2, 1)
    result = evaluate(login, "MEDIUM", "  We have a template  ")
    assert (result["complexity"], result["complexity_override_reason"]) == ("MEDIUM", "We have a template")
    for chosen, reason, field in [
        ("MEDIUM", None, "complexity_override_reason"), ("MEDIUM", "   ", "complexity_override_reason"),
        ("MEDIUM", "x" * 501, "complexity_override_reason"), ("LOW", "why", "complexity"), ("HUGE", "why", "complexity"),
    ]:
        with pytest.raises(ComplexityError) as error:
            evaluate(login, chosen, reason)
        assert error.value.field == field
    # A reason without an override isn't kept.
    assert evaluate(login, "HIGH", "same")["complexity_override_reason"] is None


def test_duration_limits_also_hold_for_the_chosen_level():
    with pytest.raises(ComplexityError, match="under 4 hours"):
        evaluate(answers(duration=0, size=2, learning=2), "HIGH", "important")
    with pytest.raises(ComplexityError, match="4 or more days"):
        evaluate(answers(duration=3), "LOW", "easy")


@pytest.mark.parametrize("bad", [
    None, [], "x", {}, {**answers(), "extra": 1}, {**answers(), "size": 4}, {**answers(), "size": -1},
    {**answers(), "size": True}, {**answers(), "size": "1"}, {**answers(), "size": 1.0}, {**answers(), "size": None},
])
def test_bad_answers_are_refused(bad):
    with pytest.raises(ComplexityError) as error:
        evaluate(bad)
    assert error.value.field == "complexity_answers"


def test_questionnaire_payload_matches_the_rules():
    payload = questionnaire()
    assert [len(q["options"]) for q in payload["questions"]] == [4, 4, 3, 3, 3, 3, 3]
    assert payload["max_score"] == 16 == payload["bands"][-1]["max_score"]
