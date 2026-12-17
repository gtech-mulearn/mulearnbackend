"""Shared request helper for the notification and push endpoint tests."""
from rest_framework.test import APIRequestFactory

from db.user import DynamicUser
from utils.permission import invalidate_dynamic_access
from utils.tests.unmanaged_db import bearer
from utils.types import ManagementType


def hit(view_cls, method, path, user, roles, data=None, **kwargs):
    """Call a view as `user` carrying a signed JWT with `roles`."""
    factory = APIRequestFactory()
    request = getattr(factory, method)(
        path, data, format="json", HTTP_AUTHORIZATION=bearer(user, roles)
    )
    return view_cls.as_view()(request, **kwargs)


def grant_push(user_id: str, grant_id: str | None = None) -> None:
    """Grant `user_id` the Push Notifications capability (a DynamicUser row).
    The test class must create the DynamicRole and DynamicUser tables."""
    DynamicUser.objects.create(
        id=grant_id or f"du-{user_id}",
        type=ManagementType.PUSH_NOTIFICATIONS.value,
        user_id=user_id,
        created_by_id=user_id,
        updated_by_id=user_id,
    )
    invalidate_dynamic_access(ManagementType.PUSH_NOTIFICATIONS.value)
