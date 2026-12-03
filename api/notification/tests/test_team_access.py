"""Announcements, the activity log and the push admin endpoints are open to
verified Admins and to users granted the Push Notifications capability. Roles
alone (Fellow, Associate) grant nothing. Only Admins may change engine
settings. Run ONLY with the in-memory SQLite env."""
from api.dashboard.dynamic_management.dynamic_management_view import DynamicUserAPI
from api.notification.activity_log_view import ActivityLogAPI
from api.notification.notification_view import BroadcastNotificationListAPI
from api.notification.tests.helpers import hit
from api.push.views import (
    AdminAudienceOptionsAPI,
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

CAPABILITY_GETS = [
    (BroadcastNotificationListAPI, "/api/v1/notification/broadcast/list/all/"),
    (ActivityLogAPI, "/api/v1/notification/activity-log/"),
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

    def test_roles_alone_grant_nothing(self):
        make_user("as1", {"Associate": True})
        make_user("f1", {"Fellow": True})
        for user, role in [("as1", "Associate"), ("f1", "Fellow")]:
            for view, path in CAPABILITY_GETS:
                assert hit(view, "get", path, user, [role]).data["hasError"] is True, (role, view)

    def test_the_capability_opens_announcements_log_and_push(self):
        make_user("s1", {"Student": True})
        _grant_push("s1", "du-s1")
        for view, path in CAPABILITY_GETS:
            assert hit(view, "get", path, "s1", ["Student"]).data["hasError"] is False, view

    def test_verified_admin_needs_no_grant(self):
        make_user("a1", {"Admins": True})
        for view, path in CAPABILITY_GETS:
            assert hit(view, "get", path, "a1", ["Admins"]).data["hasError"] is False, view

    def test_unverified_admin_is_refused_everywhere(self):
        make_user("a2", {"Admins": False})
        for view, path in CAPABILITY_GETS:
            assert hit(view, "get", path, "a2", ["Admins"]).data["hasError"] is True, view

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

    def _grant_via_api(self, granter: str, roles: list[str], muid: str):
        return hit(
            DynamicUserAPI,
            "post",
            "/api/v1/dashboard/dynamic-management/dynamic-user/create/",
            granter,
            roles,
            {"type": ManagementType.PUSH_NOTIFICATIONS.value, "user": muid},
        )

    def test_unverified_admin_cannot_grant_itself_the_capability(self):
        # Otherwise the grant would reopen everything the verified-Admin check closes.
        make_user("a3", {"Admins": False})
        r = self._grant_via_api("a3", ["Admins"], "a3@mulearn")
        assert r.data["hasError"] is True and DynamicUser.objects.count() == 0
        for view, path in CAPABILITY_GETS:
            assert hit(view, "get", path, "a3", ["Admins"]).data["hasError"] is True, view

    def test_verified_admin_can_grant_the_capability(self):
        make_user("a1", {"Admins": True})
        make_user("s2", {"Student": True})
        r = self._grant_via_api("a1", ["Admins"], "s2@mulearn")
        assert r.data["hasError"] is False, r.data
        for view, path in CAPABILITY_GETS:
            assert hit(view, "get", path, "s2", ["Student"]).data["hasError"] is False, view

    def test_role_audience_options_list_each_title_once(self):
        admin = make_user("a1", {"Admins": True})
        for i in range(2):
            Role.objects.create(
                id=f"role-mentor-{i}", title="Mentor", created_by=admin, updated_by=admin
            )
        r = hit(
            AdminAudienceOptionsAPI,
            "get",
            "/api/v1/push/admin/audience-options/?type=roles&search=Mentor",
            "a1",
            ["Admins"],
        )
        assert r.data["hasError"] is False, r.data
        assert r.data["response"]["options"] == [{"id": "Mentor", "label": "Mentor"}]
