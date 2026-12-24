"""Push admin endpoints write one SystemActionLog row per change.
Run ONLY with the in-memory SQLite env."""
from unittest import mock

from django.core.cache import cache
from django.db import connection, transaction
from django.test import override_settings

from api.notification.tests.helpers import hit
from api.push import config as push_config
from api.push import fcm
from api.push.views import (
    AdminAudienceOptionsAPI,
    AdminCampaignActionAPI,
    AdminCampaignAPI,
    AdminConfigAPI,
    AdminTestAPI,
)
from db.company import Company
from db.mentor import SystemActionLog
from db.organization import (
    Country,
    District,
    OrgAffiliation,
    Organization,
    State,
    Zone,
)
from db.push import (
    PushCampaign,
    PushConfig,
    PushDeliveryLog,
    UserPushDevice,
    UserPushPreference,
)
from db.task import InterestGroup
from db.user import DynamicRole, DynamicUser, Role, User, UserRoleLink
from utils.permission import invalidate_dynamic_access
from utils.tests.unmanaged_db import UnmanagedDbTestCase, make_user
from utils.types import ManagementType

P = "/api/v1/push/admin/"
CHUNK = "mu_celery.push_tasks.send_campaign_chunk.delay"


@override_settings(FIREBASE_CREDENTIALS='{"x": 1}', PUSH_ENABLED=True)
class PushAdminAuditTests(UnmanagedDbTestCase):
    MODELS = [
        User,
        Role,
        UserRoleLink,
        DynamicRole,
        DynamicUser,
        SystemActionLog,
        PushCampaign,
        PushConfig,
        PushDeliveryLog,
        UserPushDevice,
        UserPushPreference,
    ]

    def setUp(self):
        super().setUp()
        self.fellow = make_user("f1", {"Fellow": True})
        self.admin = make_user("a1", {"Admins": True})
        DynamicUser.objects.create(
            id="du1",
            type=ManagementType.PUSH_NOTIFICATIONS.value,
            user=self.fellow,
            created_by=self.admin,
            updated_by=self.admin,
        )
        invalidate_dynamic_access(ManagementType.PUSH_NOTIFICATIONS.value)

    def test_ungranted_user_cannot_access_push_admin_but_admin_can(self):
        make_user("s1", {"Student": True})
        make_user("assoc1", {"Associate": True})
        r_student = hit(AdminCampaignAPI, "get", P, "s1", ["Student"])
        self.assertTrue(r_student.data["hasError"])
        # Roles alone (even Associate) no longer grant access without DynamicUser.
        r_assoc = hit(AdminCampaignAPI, "get", P, "assoc1", ["Associate"])
        self.assertTrue(r_assoc.data["hasError"])
        # Verified Admins always have access.
        r_admin = hit(AdminCampaignAPI, "get", P, "a1", ["Admins"])
        self.assertFalse(r_admin.data["hasError"])

    def rows(self, action):
        return SystemActionLog.objects.filter(action_type=action)

    def create_campaign(self):
        r = hit(
            AdminCampaignAPI, "post", P, "f1", ["Fellow"],
            {"title": "Hello", "body": "World", "audience": {"type": "all"}},
        )
        assert r.data["hasError"] is False, r.data
        return r.data["response"]["id"]

    def act(self, cid, action):
        return hit(
            AdminCampaignActionAPI, "post", P, "f1", ["Fellow"],
            campaign_id=cid, action=action,
        )

    def test_campaign_create_send_cancel_are_logged(self):
        cid = self.create_campaign()
        with mock.patch(CHUNK):
            self.assertFalse(self.act(cid, "send").data["hasError"])
        self.assertFalse(self.act(cid, "cancel").data["hasError"])
        create = self.rows("PUSH_CAMPAIGN_CREATE").get()
        self.assertEqual(create.entity_name, "push_campaign")
        self.assertEqual(create.entity_id, str(cid))
        self.assertEqual(create.new_data["title"], "Hello")
        send = self.rows("PUSH_CAMPAIGN_SEND").get()
        self.assertIn("people", send.remarks)
        self.assertEqual(self.rows("PUSH_CAMPAIGN_CANCEL").count(), 1)
        self.assertEqual(SystemActionLog.objects.count(), 3)
        for row in SystemActionLog.objects.all():
            self.assertEqual(row.new_data["_audit"]["title"], "Hello", row.action_type)

    def test_send_twice_logs_once(self):
        cid = self.create_campaign()
        with mock.patch(CHUNK):
            self.assertFalse(self.act(cid, "send").data["hasError"])
            second = self.act(cid, "send")
        self.assertTrue(second.data["hasError"])
        self.assertEqual(self.rows("PUSH_CAMPAIGN_SEND").count(), 1)

    def test_send_rolls_back_when_the_log_fails(self):
        cid = self.create_campaign()
        with mock.patch(CHUNK), mock.patch(
            "api.notification.audit.record", side_effect=RuntimeError("boom")
        ):
            response = self.act(cid, "send")
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("boom", str(response.data))
        self.assertEqual(PushCampaign.objects.get(id=cid).status, "draft")

    def test_send_queues_the_chunk_only_after_commit(self):
        cid = self.create_campaign()
        from api.notification import audit as audit_mod

        real = audit_mod.record
        with mock.patch(CHUNK) as delay:
            def check_then_record(*a, **kw):
                delay.assert_not_called()  # still inside the open transaction
                return real(*a, **kw)

            with mock.patch("api.notification.audit.record", side_effect=check_then_record):
                self.assertFalse(self.act(cid, "send").data["hasError"])
            delay.assert_called_once_with(cid, None)

    def test_failed_log_never_queues_the_chunk(self):
        cid = self.create_campaign()
        with mock.patch(CHUNK) as delay, mock.patch(
            "api.notification.audit.record", side_effect=RuntimeError("boom")
        ):
            response = self.act(cid, "send")
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("boom", str(response.data))
        delay.assert_not_called()

    def test_test_push_without_device_is_logged_with_outcome(self):
        with mock.patch.object(fcm, "send_multicast", return_value=[]):
            r = hit(AdminTestAPI, "post", P, "f1", ["Fellow"], {"title": "T", "body": "B"})
        self.assertTrue(r.data["hasError"])
        row = self.rows("PUSH_TEST_SEND").get()
        self.assertEqual(row.entity_name, "push_test")
        self.assertEqual(row.entity_id, "f1")
        self.assertEqual(row.new_data["title"], "T")
        self.assertEqual(row.new_data["_audit"]["title"], "T")
        self.assertEqual(row.new_data["outcome"]["sent"], 0)

    def test_test_push_when_not_configured_is_logged(self):
        with override_settings(FIREBASE_CREDENTIALS=""):
            r = hit(AdminTestAPI, "post", P, "f1", ["Fellow"], {})
        self.assertTrue(r.data["hasError"])
        row = self.rows("PUSH_TEST_SEND").get()
        self.assertEqual(row.new_data["outcome"], {"error": "not configured"})

    def test_config_patch_is_all_or_nothing(self):
        r = hit(
            AdminConfigAPI, "patch", P, "a1", ["Admins"],
            {"global": {"daily_cap": 2}, "rules": {"NOPE": {}}},
        )
        self.assertTrue(r.data["hasError"])
        self.assertEqual(PushConfig.objects.count(), 0)
        self.assertEqual(SystemActionLog.objects.count(), 0)

    def test_config_patch_that_changes_nothing_saves_and_logs_nothing(self):
        r = hit(AdminConfigAPI, "patch", P, "a1", ["Admins"], {"global": {}})
        self.assertFalse(r.data["hasError"], r.data)
        self.assertEqual(PushConfig.objects.count(), 0)
        self.assertEqual(SystemActionLog.objects.count(), 0)
        hit(AdminConfigAPI, "patch", P, "a1", ["Admins"], {"global": {"daily_cap": 2}})
        stamp = PushConfig.objects.get(key="global").updated_at
        r = hit(AdminConfigAPI, "patch", P, "a1", ["Admins"], {"global": {"daily_cap": 2}})
        self.assertFalse(r.data["hasError"], r.data)
        self.assertEqual(PushConfig.objects.get(key="global").updated_at, stamp)
        self.assertEqual(SystemActionLog.objects.count(), 1)

    def test_config_patch_logs_before_and_after(self):
        r = hit(
            AdminConfigAPI, "patch", P, "a1", ["Admins"], {"global": {"daily_cap": 2}}
        )
        self.assertFalse(r.data["hasError"], r.data)
        row = self.rows("PUSH_CONFIG_UPDATE").get()
        self.assertEqual(row.entity_name, "push_config")
        self.assertEqual(row.entity_id, "config")
        self.assertEqual(row.old_data, {"global": {}})
        self.assertEqual(row.new_data["global"], {"daily_cap": 2})
        self.assertIsNone(row.new_data["_audit"]["title"])

    def test_config_cache_is_cleared_only_after_commit(self):
        push_config.get_config()  # warm the cache with the defaults
        self.assertIsNotNone(cache.get(push_config.CACHE_KEY))
        with transaction.atomic():
            push_config.set_config("global", {"daily_cap": 2}, "a1")
            # A reader inside the open transaction window must not be able
            # to re-cache the old values; the cache stays until commit.
            self.assertIsNotNone(cache.get(push_config.CACHE_KEY))
        self.assertIsNone(cache.get(push_config.CACHE_KEY))
        self.assertEqual(push_config.get_config()["global"]["daily_cap"], 2)

    def test_config_cache_survives_a_rolled_back_change(self):
        push_config.get_config()
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                push_config.set_config("global", {"daily_cap": 2}, "a1")
                raise RuntimeError
        self.assertIsNotNone(cache.get(push_config.CACHE_KEY))
        self.assertEqual(PushConfig.objects.count(), 0)


class AdminAudienceOptionsTests(UnmanagedDbTestCase):
    MODELS = [
        DynamicUser,
        DynamicRole,
        UserRoleLink,
        Role,
        InterestGroup,
        Company,
        Organization,
        OrgAffiliation,
        District,
        Zone,
        State,
        Country,
        User,
    ]

    def setUp(self):
        super().setUp()
        admin = make_user("a1", {"Admins": True})
        make_user("u1", {"Student": True})
        make_user("f1", {"Fellow": True})
        DynamicUser.objects.create(
            id="du-f1",
            type=ManagementType.PUSH_NOTIFICATIONS.value,
            user_id="f1",
            created_by_id=admin.id,
            updated_by_id=admin.id,
        )
        invalidate_dynamic_access(ManagementType.PUSH_NOTIFICATIONS.value)

        country = Country.objects.create(id="c1", name="India", created_by=admin, updated_by=admin)
        state = State.objects.create(id="s1", name="Kerala", country=country, created_by=admin, updated_by=admin)
        zone = Zone.objects.create(id="z1", name="Central", state=state, created_by=admin, updated_by=admin)
        district = District.objects.create(id="d1", name="Kottayam", zone=zone, created_by=admin, updated_by=admin)
        Organization.objects.create(
            id="org-college",
            title="St Josephs College",
            code="SJC",
            org_type="College",
            district=district,
            created_by=admin,
            updated_by=admin,
        )
        Organization.objects.create(
            id="org-company",
            title="Acme Corp",
            code="ACME",
            org_type="Company",
            district=district,
            created_by=admin,
            updated_by=admin,
        )
        InterestGroup.objects.create(
            id="ig-1",
            name="Web Dev",
            code="WEB",
            created_by=admin,
            updated_by=admin,
        )

    def tearDown(self):
        with connection.cursor() as cursor:
            for model in (
                InterestGroup,
                Company,
                Organization,
                OrgAffiliation,
                District,
                Zone,
                State,
                Country,
                DynamicUser,
                DynamicRole,
                UserRoleLink,
                Role,
                User,
            ):
                cursor.execute(f'DELETE FROM "{model._meta.db_table}"')
        super().tearDown()

    def test_ungranted_user_is_refused(self):
        for kind in ("roles", "igs", "colleges", "muids"):
            res = hit(
                AdminAudienceOptionsAPI,
                "get",
                f"{P}audience-options/",
                "u1",
                ["Student"],
                {"type": kind},
            )
            self.assertTrue(res.data["hasError"], kind)

    def test_granted_user_and_admin_can_search_all_audience_types(self):
        cases = [
            ("roles", "stu", [{"id": "Student", "label": "Student"}]),
            ("igs", "web", [{"id": "ig-1", "label": "Web Dev"}]),
            ("colleges", "sjc", [{"id": "org-college", "label": "St Josephs College (SJC)"}]),
            ("muids", "u1", [{"id": "u1@mulearn", "label": "u1 (u1@mulearn)"}]),
        ]
        for uid, roles in [("f1", ["Fellow"]), ("a1", ["Admins"])]:
            for kind, search, expected in cases:
                res = hit(
                    AdminAudienceOptionsAPI,
                    "get",
                    f"{P}audience-options/",
                    uid,
                    roles,
                    {"type": kind, "search": search},
                )
                self.assertFalse(res.data["hasError"], (uid, kind, res.data))
                self.assertEqual(res.data["response"]["options"], expected)

        bad = hit(
            AdminAudienceOptionsAPI,
            "get",
            f"{P}audience-options/",
            "a1",
            ["Admins"],
            {"type": "invalid"},
        )
        self.assertTrue(bad.data["hasError"])

    def test_audience_options_paginates_with_keyset_and_page_index(self):
        # Multiple users: verify keyset cursor pagination across muids without duplicates.
        make_user("u2", {"Student": True})
        make_user("u3", {"Student": True})

        page1 = hit(
            AdminAudienceOptionsAPI,
            "get",
            f"{P}audience-options/",
            "a1",
            ["Admins"],
            {"type": "muids", "perPage": 2},
        )
        self.assertFalse(page1.data["hasError"], page1.data)
        p1_opts = page1.data["response"]["options"]
        p1_meta = page1.data["response"]["pagination"]
        self.assertEqual(len(p1_opts), 2)
        self.assertTrue(p1_meta["hasNext"])
        self.assertEqual(p1_meta["nextCursor"], p1_opts[-1]["id"])

        page2 = hit(
            AdminAudienceOptionsAPI,
            "get",
            f"{P}audience-options/",
            "a1",
            ["Admins"],
            {"type": "muids", "perPage": 2, "after": p1_meta["nextCursor"]},
        )
        self.assertFalse(page2.data["hasError"], page2.data)
        p2_opts = page2.data["response"]["options"]
        self.assertTrue(p2_opts)
        self.assertTrue({o["id"] for o in p1_opts}.isdisjoint({o["id"] for o in p2_opts}))

        # Roles also report pagination metadata accurately.
        r1 = hit(
            AdminAudienceOptionsAPI,
            "get",
            f"{P}audience-options/",
            "a1",
            ["Admins"],
            {"type": "roles", "perPage": 1, "pageIndex": 1},
        )
        self.assertEqual(len(r1.data["response"]["options"]), 1)
        self.assertTrue(r1.data["response"]["pagination"]["hasNext"])
