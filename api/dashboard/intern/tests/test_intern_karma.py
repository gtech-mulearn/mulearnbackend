"""Intern karma: award and revoke keep intern_karma_activity_log and the wallet in step.

The database is mocked: these tests check which rows are written or deleted
and whose wallet changes, not the SQL.
"""
from types import SimpleNamespace
from unittest import mock

import pytest

from utils import intern_karma
from utils.types import InternKarmaSource

TASK_VERIFIED = InternKarmaSource.TASK_VERIFIED.value


@pytest.fixture
def db():
    """Mocks every database and notification call intern_karma makes."""
    with mock.patch.object(intern_karma, "InternKarmaActivityLog") as log_model, \
            mock.patch.object(intern_karma, "change_wallet_karma") as wallet, \
            mock.patch.object(intern_karma, "notify_karma_change") as notify, \
            mock.patch.object(intern_karma, "_revoke_legacy_log") as legacy:
        log_model.objects.create.return_value = SimpleNamespace(id="log-1")
        yield SimpleNamespace(log=log_model, wallet=wallet, notify=notify, legacy=legacy)


def _task(**fields):
    return SimpleNamespace(**{
        "id": "task-1", "title": "Login page", "assigned_to_id": "user-b",
        "karma_awarded": 40, **fields,
    })


def _award(karma):
    return intern_karma.award_intern_karma(
        user_id="user-a", karma=karma, source=TASK_VERIFIED, hashtag="#intern-fe-login",
        actor_id="lead-1", reason="Login page", task=None, team_id="team-1",
    )


# --- hashtags ---------------------------------------------------------------

TEAM = SimpleNamespace(code="FE")


@pytest.mark.parametrize("hashtag", ["#intern-fe-login", "#intern-fe-login-page-2"])
def test_valid_hashtags(hashtag):
    assert intern_karma.intern_hashtag_error(hashtag, TEAM) is None


@pytest.mark.parametrize("hashtag", [
    "#intern-be-login",       # another team's prefix
    "#intern-fe-",            # nothing after the prefix
    "#intern-fe-Login",       # uppercase
    "#intern-fe-login--page",  # double hyphen
    "#intern-fe-login_page",  # underscore
    "#intern-fe-" + "a" * 70,  # longer than 75
])
def test_invalid_hashtags(hashtag):
    assert intern_karma.intern_hashtag_error(hashtag, TEAM)


# --- award ------------------------------------------------------------------

def test_award_logs_credits_and_notifies(db):
    _award(40)

    assert db.log.objects.create.call_args.kwargs["karma"] == 40
    db.wallet.assert_called_once_with("user-a", 40, "lead-1")
    assert db.notify.call_args.args[1] == "user-a"
    assert db.notify.call_args.kwargs["entity_type"] == intern_karma.INTERN_KARMA_ENTITY


def test_zero_award_is_logged_without_wallet_or_notification(db):
    _award(0)

    db.log.objects.create.assert_called_once()
    db.wallet.assert_not_called()
    db.notify.assert_not_called()


# --- revoke -----------------------------------------------------------------

def _rows(db, rows):
    db.log.objects.filter.return_value.values_list.return_value = rows


def test_revoke_debits_the_user_on_the_log_row_not_the_current_assignee(db):
    # Verified for user A, then reassigned to user B: A gave nothing back yet.
    _rows(db, [("log-1", "user-a", 40)])

    assert intern_karma.revoke_intern_task_karma(_task(assigned_to_id="user-b"), "lead-1") == 40

    db.wallet.assert_called_once_with("user-a", -40, "lead-1")
    assert db.notify.call_args.args[1] == "user-a"


def test_revoke_deletes_only_the_rows_it_counted(db):
    _rows(db, [("log-1", "user-a", 40), ("log-2", "user-a", 10)])
    task_rows = db.log.objects.filter.return_value
    counted = mock.Mock(name="id_in_queryset")
    db.log.objects.filter.side_effect = lambda **kwargs: counted if "id__in" in kwargs else task_rows

    assert intern_karma.revoke_intern_task_karma(_task(), "lead-1") == 50

    db.log.objects.filter.assert_any_call(id__in=["log-1", "log-2"])
    counted.delete.assert_called_once_with()
    task_rows.delete.assert_not_called()
    assert [c.args for c in db.wallet.call_args_list] == [
        ("user-a", -40, "lead-1"), ("user-a", -10, "lead-1"),
    ]


def test_revoke_of_a_zero_karma_verify_removes_the_row_only(db):
    _rows(db, [("log-1", "user-a", 0)])

    assert intern_karma.revoke_intern_task_karma(_task(karma_awarded=0), "lead-1") == 0

    db.log.objects.filter.assert_any_call(id__in=["log-1"])
    db.wallet.assert_not_called()
    db.notify.assert_not_called()
    db.legacy.assert_not_called()


def test_revoke_falls_back_to_karma_activity_log_for_old_verifications(db):
    _rows(db, [])
    db.legacy.return_value = (40, "kal-1")

    assert intern_karma.revoke_intern_task_karma(_task(), "lead-1") == 40

    db.wallet.assert_called_once_with("user-b", -40, "lead-1")
    assert db.notify.call_args.args[5] == "kal-1"
