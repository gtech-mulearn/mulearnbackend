"""Soft-deleted tasks earn no karma and are not found by the admin task API."""
from types import SimpleNamespace
from unittest import mock

import pytest

from api.dashboard.task.dash_task_view import TaskAPI
from db.task import TaskList
from utils import karma


def test_add_karma_ignores_deleted_tasks():
    with mock.patch.object(karma.TaskList.objects, "filter") as task_filter:
        task_filter.return_value.first.return_value = None
        assert karma.add_karma("u1", "#gone", "admin") is False
    task_filter.assert_called_once_with(hashtag="#gone", is_deleted=False)


def _unwrapped(method):
    handler = getattr(TaskAPI, method)
    while hasattr(handler, "__wrapped__"):
        handler = handler.__wrapped__
    return handler


def test_task_api_get_does_not_find_deleted_tasks():
    with mock.patch.object(TaskList.objects, "get", side_effect=TaskList.DoesNotExist) as task_get:
        response = _unwrapped("get")(TaskAPI(), SimpleNamespace(data={}), "t1")
    assert response.status_code == 404
    assert task_get.call_args.kwargs["is_deleted"] is False


@pytest.mark.parametrize("method", ["put", "delete"])
def test_task_api_does_not_change_deleted_tasks(method):
    view = "api.dashboard.task.dash_task_view"
    with mock.patch.object(TaskList.objects, "select_for_update") as locked, \
            mock.patch(f"{view}.transaction.atomic"), \
            mock.patch(f"{view}.User"), \
            mock.patch(f"{view}.JWTUtils.fetch_user_id", return_value="u1"):
        task_filter = locked.return_value.select_related.return_value.filter
        task_filter.return_value.first.return_value = None
        response = _unwrapped(method)(TaskAPI(), SimpleNamespace(data={}), "t1")
    assert response.status_code == 404
    assert task_filter.call_args.kwargs["is_deleted"] is False
