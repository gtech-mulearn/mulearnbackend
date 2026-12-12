"""PATCH validates the task as it exists after a competing reassignment commits."""
import contextlib
from types import SimpleNamespace
from unittest import mock

import pytest

from api.dashboard.intern.manage.tasks import serializers, tasks_views
from db.intern import InternTask, InternTeam
from db.user import User
from utils.types import RoleType


@pytest.mark.parametrize("supply_matching_hashtag", [False, True])
def test_patch_resending_original_assignee_after_team_move(supply_matching_hashtag):
    original_team = InternTeam(id="a", code="fe")
    original_user = User(id="first", muid="first@mulearn")
    current_team = InternTeam(id="b", code="be")
    task = InternTask(id="task", team=current_team, assigned_to_id="second",
                      hashtag="#intern-be-login", is_verified=False)
    data = {"assigned_to": original_user.muid}
    if supply_matching_hashtag:
        data["hashtag"] = "#intern-fe-login"
    request = SimpleNamespace(data=data)
    membership = SimpleNamespace(team=original_team, team_id=original_team.id)

    with mock.patch("utils.permission.current_roles", return_value=frozenset([RoleType.ADMIN.value])), \
            mock.patch.object(tasks_views.JWTUtils, "fetch_user_id", return_value="admin"), \
            mock.patch.object(tasks_views.transaction, "atomic", contextlib.nullcontext), \
            mock.patch.object(tasks_views, "scoped_tasks") as scoped, \
            mock.patch.object(User.objects, "filter") as users, \
            mock.patch.object(serializers, "current_membership", return_value=membership), \
            mock.patch.object(serializers, "working_membership_error", return_value=None), \
            mock.patch.object(task, "save") as save, \
            mock.patch("db.mentor.SystemActionLog.objects") as audit:
        locked = scoped.return_value.select_for_update.return_value
        locked.filter.return_value.first.return_value = task
        users.return_value.first.return_value = original_user
        response = tasks_views.ManageInternTaskAPI().patch(request, task.id)

    scoped.return_value.select_for_update.assert_called_once_with(of=("self",))
    if supply_matching_hashtag:
        save.assert_called_once()
        assert (task.assigned_to_id, task.team_id, task.hashtag) == ("first", "a", "#intern-fe-login")
        audit.create.assert_called_once()
    else:
        assert "needs a new hashtag" in str(response.data)
        save.assert_not_called()
        audit.create.assert_not_called()


@pytest.fixture
def task_after_verification():
    """An unlocked read is stale. Only the locked read sees the committed award."""
    fields = dict(id="task", team=InternTeam(id="a", code="fe"), hashtag="#intern-fe-login")
    stale = InternTask(**fields, is_verified=False, karma_awarded=0)
    verified = InternTask(**fields, is_verified=True, karma_awarded=15, verified_by_id="lead")
    with mock.patch("utils.permission.current_roles", return_value=frozenset([RoleType.ADMIN.value])), \
            mock.patch.object(tasks_views.JWTUtils, "fetch_user_id", return_value="admin"), \
            mock.patch.object(tasks_views.transaction, "atomic", contextlib.nullcontext), \
            mock.patch.object(tasks_views, "scoped_tasks") as scoped, \
            mock.patch.object(InternTask, "save", autospec=True) as save, \
            mock.patch.object(InternTask, "delete", autospec=True) as delete, \
            mock.patch("db.mentor.SystemActionLog.objects"):
        scoped.return_value.filter.return_value.first.return_value = stale
        locked = scoped.return_value.select_for_update.return_value
        locked.filter.return_value.first.return_value = verified
        yield verified, save, delete


def test_remark_patch_preserves_committed_verification(task_after_verification):
    task, save, _ = task_after_verification
    request = SimpleNamespace(data={"remark": "Reviewed"})
    tasks_views.ManageInternTaskAPI().patch(request, task.id)
    save.assert_called_once_with(task)
    assert (task.remark, task.is_verified, task.karma_awarded, task.verified_by_id) == (
        "Reviewed", True, 15, "lead",
    )


def test_hashtag_patch_after_verification_is_rejected(task_after_verification):
    task, save, _ = task_after_verification
    request = SimpleNamespace(data={"hashtag": "#intern-fe-other"})
    response = tasks_views.ManageInternTaskAPI().patch(request, task.id)
    assert "verified task's hashtag" in str(response.data)
    save.assert_not_called()


def test_delete_after_verification_preserves_task(task_after_verification):
    task, _, delete = task_after_verification
    response = tasks_views.ManageInternTaskAPI().delete(SimpleNamespace(), task.id)
    assert "Cannot delete a verified task" in str(response.data)
    delete.assert_not_called()
