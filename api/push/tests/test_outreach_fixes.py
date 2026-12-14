"""Push endpoints changed for the app's Outreach tools.
Run ONLY with the in-memory SQLite env (see test_push_logic.py)."""
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest import mock

from django.test import override_settings
from django.urls import resolve

from api.notification.activity_log_view import ActivityLogAPI
from api.notification.tests.helpers import grant_push, hit
from api.push import fcm
from api.push.views import (
    AdminCampaignActionAPI,
    AdminCampaignDetailAPI,
    AdminConfigAPI,
    AdminTestAPI,
    GLOBAL_LIMITS,
    PreferenceAPI,
)
from db.mentor import SystemActionLog
from db.push import (
    PushCampaign,
    PushConfig,
    PushDeliveryLog,
    UserPushDevice,
    UserPushPreference,
)
from db.user import DynamicRole, DynamicUser, Role, User, UserRoleLink
from utils.tests.unmanaged_db import UnmanagedDbTestCase, make_user

PREFS = "/api/v1/push/preferences/"
ADMIN = "/api/v1/push/admin/"
ADMIN_MODELS = [User, Role, UserRoleLink, DynamicRole, DynamicUser, SystemActionLog]
CHUNK = "mu_celery.push_tasks.send_campaign_chunk.delay"


class QuietHoursSwitchTests(UnmanagedDbTestCase):
    """quiet_hours_enabled is derived from the stored hours: equal hours mean
    no quiet hours, which the sending policy already honours."""

    MODELS = [User, UserPushPreference, PushConfig]

    def setUp(self):
        super().setUp()
        make_user("u1")

    def get(self):
        return hit(PreferenceAPI, "get", PREFS, "u1", [])

    def patch(self, data):
        return hit(PreferenceAPI, "patch", PREFS, "u1", [], data)

    def stored(self):
        p = UserPushPreference.objects.get(user_id="u1")
        return p.quiet_start, p.quiet_end

    def test_defaults_report_quiet_hours_on(self):
        r = self.get()
        self.assertFalse(r.data["hasError"])
        self.assertEqual(r.data["response"]["quiet_start"], 22)
        self.assertEqual(r.data["response"]["quiet_end"], 8)
        self.assertIs(r.data["response"]["quiet_hours_enabled"], True)

    def test_turning_off_keeps_the_start_hour_and_reports_off(self):
        self.patch({"quiet_start": 23, "quiet_end": 7})
        r = self.patch({"quiet_hours_enabled": False})
        self.assertFalse(r.data["hasError"], r.data)
        self.assertIs(r.data["response"]["quiet_hours_enabled"], False)
        self.assertEqual(self.stored(), (23, 23))
        self.assertIs(self.get().data["response"]["quiet_hours_enabled"], False)

    def test_turning_back_on_restores_the_defaults(self):
        self.patch({"quiet_hours_enabled": False})
        r = self.patch({"quiet_hours_enabled": True})
        self.assertFalse(r.data["hasError"], r.data)
        self.assertIs(r.data["response"]["quiet_hours_enabled"], True)
        self.assertEqual(self.stored(), (22, 8))

    def test_turning_on_keeps_hours_that_are_already_different(self):
        self.patch({"quiet_start": 21, "quiet_end": 6})
        self.patch({"quiet_hours_enabled": True})
        self.assertEqual(self.stored(), (21, 6))

    def test_hours_sent_with_the_switch_win(self):
        self.patch({"quiet_hours_enabled": False})
        r = self.patch({"quiet_hours_enabled": True, "quiet_start": 1, "quiet_end": 5})
        self.assertFalse(r.data["hasError"], r.data)
        self.assertEqual(self.stored(), (1, 5))

    def test_on_with_equal_hours_is_refused_and_nothing_is_saved(self):
        r = self.patch({"quiet_hours_enabled": True, "quiet_start": 4, "quiet_end": 4})
        self.assertTrue(r.data["hasError"])
        self.assertIn("different", str(r.data["message"]))
        self.assertFalse(UserPushPreference.objects.filter(user_id="u1").exists())

    def test_the_switch_must_be_a_boolean(self):
        r = self.patch({"quiet_hours_enabled": "no"})
        self.assertTrue(r.data["hasError"])
        self.assertFalse(UserPushPreference.objects.filter(user_id="u1").exists())

    def test_the_flag_is_never_stored_as_a_column(self):
        self.patch({"quiet_hours_enabled": False, "push_enabled": False})
        p = UserPushPreference.objects.get(user_id="u1")
        self.assertFalse(p.push_enabled)
        self.assertFalse(hasattr(p, "quiet_hours_enabled"))


class CampaignDetailTests(UnmanagedDbTestCase):
    MODELS = ADMIN_MODELS + [PushCampaign]

    def setUp(self):
        super().setUp()
        self.fellow = make_user("f1", {"Fellow": True})
        make_user("s1", {"Student": True})
        grant_push("f1")
        self.campaign = PushCampaign.objects.create(
            id="c-old", title="Old news", body="B", audience={"type": "all"},
            status="sent", created_by=self.fellow,
        )

    def get(self, user, roles, cid):
        return hit(AdminCampaignDetailAPI, "get", f"{ADMIN}campaigns/{cid}/", user, roles,
                   campaign_id=cid)

    def test_returns_one_campaign_with_the_list_fields(self):
        r = self.get("f1", ["Fellow"], "c-old")
        self.assertFalse(r.data["hasError"], r.data)
        c = r.data["response"]["campaign"]
        self.assertEqual(c["id"], "c-old")
        self.assertEqual(c["title"], "Old news")
        self.assertEqual(c["status"], "sent")
        self.assertEqual(c["created_by"], "f1")
        self.assertEqual(c["audience"], {"type": "all"})

    def test_unknown_id_is_a_404(self):
        r = self.get("f1", ["Fellow"], "nope")
        self.assertEqual(r.status_code, 404)
        self.assertTrue(r.data["hasError"])

    def test_needs_the_push_capability(self):
        self.assertTrue(self.get("s1", ["Student"], "c-old").data["hasError"])

    def test_the_url_sits_beside_the_actions(self):
        self.assertIs(
            resolve(f"{ADMIN}campaigns/c-old/").func.view_class, AdminCampaignDetailAPI
        )
        self.assertIs(
            resolve(f"{ADMIN}campaigns/c-old/send/").func.view_class, AdminCampaignActionAPI
        )


@override_settings(FIREBASE_CREDENTIALS='{"x": 1}', PUSH_ENABLED=True)
class TestPushReasonTests(UnmanagedDbTestCase):
    """A test push that reaches no phone says why, as a code and a sentence."""

    MODELS = ADMIN_MODELS + [PushConfig, PushDeliveryLog, UserPushDevice, UserPushPreference]

    def setUp(self):
        super().setUp()
        self.fellow = make_user("f1", {"Fellow": True})
        grant_push("f1")

    def add_phone(self):
        UserPushDevice.objects.create(
            user=self.fellow, token="tok-1", platform="android",
            last_seen_at=datetime(2026, 12, 1, tzinfo=dt_timezone.utc),
        )

    def send(self):
        return hit(AdminTestAPI, "post", f"{ADMIN}test/", "f1", ["Fellow"],
                   {"title": "T", "body": "B"})

    def assert_reason(self, r, reason, words):
        self.assertTrue(r.data["hasError"])
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data["response"]["reason"], reason)
        self.assertEqual(r.data["response"]["sent"], 0)
        message = r.data["message"]["general"][0]
        self.assertIn(words, message)
        self.assertNotIn("{", message)  # no Python dict in the sentence

    def test_no_phone(self):
        self.assert_reason(self.send(), "no_device", "no phone")

    def test_paused_wins_over_no_phone(self):
        PushConfig.objects.create(key="global", value={"kill_switch": True})
        self.assert_reason(self.send(), "paused", "paused")

    def test_throttled_names_the_wait(self):
        self.add_phone()
        with mock.patch("api.push.throttle.reserve", return_value=17):
            r = self.send()
        self.assert_reason(r, "throttled", "17 seconds")
        self.assertEqual(r.data["response"]["retry_after"], 17)

    def test_firebase_refused(self):
        self.add_phone()
        refused = lambda tokens, *a, **kw: [fcm.TokenResult(t, False, "INTERNAL") for t in tokens]
        with mock.patch.object(fcm, "send_multicast", side_effect=refused):
            r = self.send()
        self.assert_reason(r, "failed", "Firebase")
        self.assertEqual(r.data["response"]["failed"], 1)

    def test_success_is_unchanged(self):
        self.add_phone()
        ok = lambda tokens, *a, **kw: [fcm.TokenResult(t, True) for t in tokens]
        with mock.patch.object(fcm, "send_multicast", side_effect=ok):
            r = self.send()
        self.assertFalse(r.data["hasError"], r.data)
        self.assertEqual(r.data["response"]["sent"], 1)
        self.assertNotIn("reason", r.data["response"])


class ScheduledSendAuditTests(UnmanagedDbTestCase):
    """Campaigns the scheduler starts are logged like Send now, marked
    scheduled, so Sent history lists them."""

    MODELS = ADMIN_MODELS + [PushCampaign]

    def setUp(self):
        super().setUp()
        self.fellow = make_user("f1", {"Fellow": True})
        make_user("a1", {"Admins": True})
        past = datetime.now(dt_timezone.utc) - timedelta(minutes=1)
        self.due = PushCampaign.objects.create(
            id="c-due", title="Hackathon", body="B", audience={"type": "all"},
            status="scheduled", scheduled_at=past, target_count=42, created_by=self.fellow,
        )

    def dispatch(self):
        from mu_celery.push_tasks import dispatch_due_campaigns

        with mock.patch(CHUNK) as delay:
            dispatch_due_campaigns()
        return delay

    def sends(self):
        return SystemActionLog.objects.filter(action_type="PUSH_CAMPAIGN_SEND")

    def test_a_due_campaign_starts_and_is_logged_for_its_creator(self):
        delay = self.dispatch()
        delay.assert_called_once_with("c-due", None)
        self.assertEqual(PushCampaign.objects.get(id="c-due").status, "sending")
        row = self.sends().get()
        self.assertEqual(row.actor_user_id, "f1")
        self.assertEqual(row.entity_name, "push_campaign")
        self.assertEqual(row.entity_id, "c-due")
        self.assertIs(row.new_data["scheduled"], True)
        self.assertEqual(row.new_data["_audit"]["audience_size"], 42)
        self.assertEqual(row.new_data["_audit"]["title"], "Hackathon")

    def test_sent_history_shows_the_scheduled_send(self):
        self.dispatch()
        r = hit(ActivityLogAPI, "get", "/api/v1/notification/activity-log/", "a1",
                ["Admins"], {"action": "PUSH_CAMPAIGN_SEND"})
        self.assertFalse(r.data["hasError"], r.data)
        [item] = r.data["response"]["data"]
        self.assertEqual(item["label"], "Sent push campaign")
        self.assertEqual(item["actor"]["muid"], "f1@mulearn")
        self.assertEqual(item["title"], "Hackathon")
        self.assertEqual(item["new_data"], {"scheduled": True})
        self.assertEqual(item["campaign"]["status"], "sending")

    def test_a_second_run_logs_nothing_more(self):
        self.dispatch()
        self.dispatch()
        self.assertEqual(self.sends().count(), 1)

    def test_not_yet_due_and_already_claimed_are_left_alone(self):
        PushCampaign.objects.filter(id="c-due").update(
            scheduled_at=datetime.now(dt_timezone.utc) + timedelta(hours=1)
        )
        delay = self.dispatch()
        delay.assert_not_called()
        self.assertEqual(self.sends().count(), 0)

    def test_a_campaign_without_a_creator_still_goes_out_unlogged(self):
        PushCampaign.objects.filter(id="c-due").update(created_by=None)
        delay = self.dispatch()
        delay.assert_called_once_with("c-due", None)
        self.assertEqual(self.sends().count(), 0)

    def test_a_failed_log_rolls_the_start_back_and_the_others_go_on(self):
        PushCampaign.objects.create(
            id="c-two", title="Two", body="B", audience={"type": "all"}, status="scheduled",
            scheduled_at=datetime.now(dt_timezone.utc) - timedelta(minutes=2),
            created_by=self.fellow,
        )
        from api.notification import audit as audit_mod

        real = audit_mod.record

        def fail_for_due(spec, **kw):
            if kw["entity_id"] == "c-due":
                raise RuntimeError("boom")
            return real(spec, **kw)

        with mock.patch("api.notification.audit.record", side_effect=fail_for_due):
            delay = self.dispatch()
        self.assertEqual(PushCampaign.objects.get(id="c-due").status, "scheduled")
        self.assertEqual(PushCampaign.objects.get(id="c-two").status, "sending")
        delay.assert_called_once_with("c-two", None)


class ConfigLimitsTests(UnmanagedDbTestCase):
    """The settings GET says which range PATCH accepts for each number."""

    MODELS = ADMIN_MODELS + [PushConfig]

    def setUp(self):
        super().setUp()
        make_user("a1", {"Admins": True})
        make_user("f1", {"Fellow": True})
        grant_push("f1")

    def config(self, user="a1", roles=("Admins",)):
        r = hit(AdminConfigAPI, "get", f"{ADMIN}config/", user, list(roles))
        self.assertFalse(r.data["hasError"], r.data)
        return r.data["response"]

    def test_limits_are_the_ranges_patch_checks(self):
        limits = self.config()["limits"]
        self.assertEqual(limits, {k: [lo, hi] for k, (lo, hi) in GLOBAL_LIMITS.items()})
        self.assertEqual(limits["daily_cap"], [0, 50])
        self.assertEqual(limits["nudge_window_end"], [1, 24])

    def test_every_limit_names_a_global_setting(self):
        response = self.config()
        self.assertLessEqual(set(response["limits"]), set(response["global"]))

    def test_a_granted_reader_gets_the_limits_too(self):
        self.assertIn("limits", self.config("f1", ["Fellow"]))

    def test_the_bounds_are_the_ones_enforced(self):
        lo, hi = self.config()["limits"]["daily_cap"]
        ok = hit(AdminConfigAPI, "patch", f"{ADMIN}config/", "a1", ["Admins"],
                 {"global": {"daily_cap": hi}})
        self.assertFalse(ok.data["hasError"], ok.data)
        over = hit(AdminConfigAPI, "patch", f"{ADMIN}config/", "a1", ["Admins"],
                   {"global": {"daily_cap": hi + 1}})
        self.assertTrue(over.data["hasError"])


class ConfigHourRangeTests(UnmanagedDbTestCase):
    """Saved hours stay usable: quiet hours differ, the window moves forward."""

    MODELS = ADMIN_MODELS + [PushConfig]

    def setUp(self):
        super().setUp()
        make_user("a1", {"Admins": True})

    def patch(self, glob):
        return hit(AdminConfigAPI, "patch", f"{ADMIN}config/", "a1", ["Admins"],
                   {"global": glob})

    def stored(self):
        row = PushConfig.objects.filter(key="global").first()
        return dict(row.value) if row else {}

    def test_equal_default_quiet_hours_are_refused(self):
        r = self.patch({"default_quiet_start": 8})  # the default end is 8
        self.assertTrue(r.data["hasError"])
        self.assertIn("different start and end", str(r.data["message"]))
        self.assertEqual(self.stored(), {})

    def test_both_quiet_hours_move_together(self):
        r = self.patch({"default_quiet_start": 8, "default_quiet_end": 22})
        self.assertFalse(r.data["hasError"], r.data)
        self.assertEqual(r.data["response"]["global"]["default_quiet_start"], 8)

    def test_a_window_that_ends_before_it_starts_is_refused(self):
        r = self.patch({"nudge_window_end": 10})  # the default start is 10
        self.assertTrue(r.data["hasError"])
        self.assertIn("end after it starts", str(r.data["message"]))
        self.assertEqual(self.stored(), {})

    def test_the_window_may_run_to_midnight(self):
        r = self.patch({"nudge_window_start": 23, "nudge_window_end": 24})
        self.assertFalse(r.data["hasError"], r.data)

    def test_checked_against_what_is_saved(self):
        self.assertFalse(self.patch({"nudge_window_start": 6, "nudge_window_end": 9}).data["hasError"])
        r = self.patch({"nudge_window_start": 9})
        self.assertTrue(r.data["hasError"])

    def test_other_settings_save_whatever_the_hours(self):
        # A row saved before this check, with equal quiet hours, doesn't
        # block a change that doesn't touch them.
        PushConfig.objects.create(key="global", value={"default_quiet_start": 8})
        r = self.patch({"daily_cap": 5})
        self.assertFalse(r.data["hasError"], r.data)
