"""Verified Admins always have access; announcements & push endpoints refuse
unverified/ungranted users; granted users can operate push admin endpoints, and
only Admins may change engine settings. Run ONLY with the in-memory SQLite env."""
from api.notification.notification_view import BroadcastNotificationListAPI
from api.notification.tests.helpers import hit
from api.push.views import (
    AdminCampaignAPI,
    AdminConfigAPI,
    AdminStatsAPI,
)
from db.mentor import SystemActionLog
from db.notification import BroadcastNotification, BroadcastNotificationRead
from db.push import (
    PushCampaign,
    PushConfig,
    PushDeliveryLog,
    UserPushDevice,
)
from db.user import DynamicRole, DynamicUser, Role, User, UserRoleLink
from utils.permission import invalidate_dynamic_access
from utils.tests.unmanaged_db import UnmanagedDbTestCase, make_user
from utils.types import ManagementType

PUSH_GETS = [
    (AdminCampaignAPI, "/api/v1/push/admin/campaigns/"),
    (AdminStatsAPI, "/api/v1/push/admin/stats/"),
    (AdminConfigAPI, "/api/v1/push/admin/config/"),
]

TEAM_GETS = [
    (BroadcastNotificationListAPI, "/api/v1/notification/broadcast/list/all/"),
    *PUSH_GETS,
]


def _grant_push(user_id: str, grant_id: str = "du-1") -> None:
    DynamicUser.objects.create(
        id=grant_id,
        type=ManagementType.PUSH_NOTIFICATIONS.value,
        user_id=user_id,
        created_by_id=user_id,
        updated_by_id=user_id,
    )
    invalidate_dynamic_access(ManagementType.PUSH_NOTIFICATIONS.value)


class TeamAccessTests(UnmanagedDbTestCase):
    MODELS = [
        User,
        Role,
        UserRoleLink,
        DynamicRole,
        DynamicUser,
        BroadcastNotification,
        BroadcastNotificationRead,
        PushCampaign,
        PushConfig,
        PushDeliveryLog,
        UserPushDevice,
        SystemActionLog,
    ]

    def test_verified_associate_broadcast_vs_push_grant(self):
        make_user("as1", {"Associate": True})
        assert (
            hit(
                BroadcastNotificationListAPI,
                "get",
                "/api/v1/notification/broadcast/list/all/",
                "as1",
                ["Associate"],
            ).data["hasError"]
            is False
        )
        for view, path in PUSH_GETS:
            assert hit(view, "get", path, "as1", ["Associate"]).data["hasError"] is True, view
        _grant_push("as1", "du-as1")
        for view, path in PUSH_GETS:
            assert hit(view, "get", path, "as1", ["Associate"]).data["hasError"] is False, view

    def test_unverified_fellow_is_refused_everywhere(self):
        make_user("f1", {"Fellow": False})
        for view, path in TEAM_GETS:
            assert hit(view, "get", path, "f1", ["Fellow"]).data["hasError"] is True, view

    def test_granted_user_can_create_a_campaign(self):
        make_user("f2", {"Fellow": True})
        denied = hit(
            AdminCampaignAPI, "post", "/api/v1/push/admin/campaigns/", "f2", ["Fellow"],
            {"title": "Hi", "body": "There", "audience": {"type": "all"}},
        )
        assert denied.data["hasError"] is True and PushCampaign.objects.count() == 0

        _grant_push("f2", "du-f2")
        r = hit(
            AdminCampaignAPI, "post", "/api/v1/push/admin/campaigns/", "f2", ["Fellow"],
            {"title": "Hi", "body": "There", "audience": {"type": "all"}},
        )
        assert r.data["hasError"] is False and PushCampaign.objects.count() == 1

    def test_granted_user_cannot_change_engine_settings(self):
        make_user("f3", {"Fellow": True})
        _grant_push("f3", "du-f3")
        r = hit(
            AdminConfigAPI, "patch", "/api/v1/push/admin/config/", "f3", ["Fellow"],
            {"global": {"daily_cap": 2}},
        )
        assert r.data["hasError"] is True and PushConfig.objects.count() == 0

    def test_verified_admin_can_change_engine_settings(self):
        make_user("a1", {"Admins": True})
        r = hit(
            AdminConfigAPI, "patch", "/api/v1/push/admin/config/", "a1", ["Admins"],
            {"global": {"daily_cap": 2}},
        )
        assert r.data["hasError"] is False
