"""Push endpoints changed for the app's Outreach tools.
Run ONLY with the in-memory SQLite env (see test_push_logic.py)."""
from api.notification.tests.helpers import hit
from api.push.views import PreferenceAPI
from db.push import PushConfig, UserPushPreference
from db.user import User
from utils.tests.unmanaged_db import UnmanagedDbTestCase, make_user

PREFS = "/api/v1/push/preferences/"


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
