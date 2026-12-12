"""Task verify runs every check on the locked task row.

The task is loaded once with select_for_update, and the scope, self-review
and already-verified checks all use that row. So a reassignment between a
check and the award can't let a Lead verify (and be credited for) their own
task. The database is mocked.
"""
import contextlib
from types import SimpleNamespace
from unittest import mock

import pytest

from api.dashboard.intern.manage.tasks import tasks_views
from utils.types import RoleType

LEAD_ID = "lead-1"


def _task(**fields):
    return SimpleNamespace(**{
        "id": "task-1", "title": "Login page", "hashtag": "#intern-fe-login", "team_id": "team-1",
        "assigned_to_id": "intern-1", "is_verified": False, "save": mock.Mock(), **fields,
    })


@pytest.fixture
def verify():
    """Calls the verify view as a Lead, with the locked read returning `locked`."""
    with mock.patch.object(tasks_views.JWTUtils, "fetch_user_id", return_value=LEAD_ID), \
            mock.patch("utils.permission.current_roles", return_value=frozenset([RoleType.INTERN_LEAD.value])), \
            mock.patch("utils.intern_permissions.JWTUtils.fetch_user_id", return_value=LEAD_ID), \
            mock.patch("utils.intern_permissions.JWTUtils.fetch_role", return_value=[RoleType.INTERN_LEAD.value]), \
            mock.patch.object(tasks_views.transaction, "atomic", contextlib.nullcontext), \
            mock.patch.object(tasks_views, "scoped_tasks") as scoped, \
            mock.patch.object(tasks_views, "award_intern_karma") as award, \
            mock.patch("db.mentor.SystemActionLog.objects") as action_log:

        def run(locked, data=None):
            locking = scoped.return_value.select_for_update.return_value
            locking.filter.return_value.first.return_value = locked
            request = SimpleNamespace(data=data if data is not None else {"karma_awarded": 10})
            response = tasks_views.ManageInternTaskVerifyAPI().post(request, task_id="task-1")
            return SimpleNamespace(response=response, scoped=scoped, award=award, action_log=action_log)

        yield run


def test_verify_reads_the_task_with_a_row_lock(verify):
    result = verify(_task())

    result.scoped.return_value.select_for_update.assert_called_once_with(of=("self",))
    result.award.assert_called_once()


def test_lead_cannot_verify_a_task_that_is_now_their_own(verify):
    # The task was reassigned to the Lead: the locked row shows the new assignee.
    result = verify(_task(assigned_to_id=LEAD_ID))

    assert "own task" in str(result.response.data)
    result.award.assert_not_called()


def test_verify_stops_if_the_locked_row_is_already_verified(verify):
    result = verify(_task(is_verified=True))

    assert "already verified" in str(result.response.data)
    result.award.assert_not_called()


def test_task_outside_the_callers_scope_is_not_found(verify):
    result = verify(None)

    assert "not found" in str(result.response.data)
    result.award.assert_not_called()


def test_zero_karma_verify_still_logs(verify):
    result = verify(_task(), data={})

    assert result.award.call_args.kwargs["karma"] == 0
    assert result.award.call_args.kwargs["user_id"] == "intern-1"
