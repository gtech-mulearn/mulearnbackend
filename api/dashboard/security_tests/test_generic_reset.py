"""Security audit P1.6 (H4): forgot-password must not reveal who has an account.

Before this change:
- main forgot-password answered "User not exist" for an unknown email or muID
  and "Forgot Password Email Send Successfully" for a real one;
- it sent the email inside the request (SMTP, 1-2 s), so a real account was
  also slower to answer;
- nothing limited how many reset emails one inbox could get;
- Launchpad said "No company/recruiter found with this email", answered
  "Failed to send reset email" only for real accounts, and crashed (500) when
  two companies shared a poc_email;
- muFIFA verify-task answered "user does not exist" for a wrong muID + email.

Real tables in in-memory SQLite. Run with the SQLite environment only:

    DATABASE_ENGINE=django.db.backends.sqlite3 DATABASE_NAME=":memory:" \
    DATABASE_USER= DATABASE_PASSWORD= DATABASE_HOST= DATABASE_PORT= \
    python -m pytest api/dashboard/security_tests/test_generic_reset.py \
        -p no:cacheprovider
"""
import os
import threading
import time
import uuid
from datetime import timedelta
from unittest import mock

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from db.launchpad import LaunchpadCompanies, LaunchpadRecruiters
from db.user import ForgotPassword, User
from utils.tests.unmanaged_db import UnmanagedDbTestCase

try:
    from utils.password_reset import wait_for_pending_reset_mail
except ImportError:  # older code: the email was queued (or sent) in the request
    def wait_for_pending_reset_mail(timeout=5.0):
        return True

MAIN_URL = "/api/v1/dashboard/user/forgot-password/"
LAUNCHPAD_URL = "/api/v1/launchpad/forgot-password/"
MUFIFA_URL = "/api/v1/integrations/mufifa/verify-task/"

# Literal, so this file imports on the code before the change too.
GENERIC = "If an account exists for this email or μID, a password reset link has been sent."
LAUNCHPAD_GENERIC = "If an account with this email exists, a password reset link has been sent."

FRONTEND = "https://launchpad.test.invalid"
_LOCMEM = {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
NO_REDIS = {"default": _LOCMEM, "redis": _LOCMEM}


def _body(response):
    """The response body with nothing that may differ between two calls."""
    return response.json()


class _Base(UnmanagedDbTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        # Celery queue: record what would be queued, send nothing.
        self.delay = mock.patch("mu_celery.task.send_email.delay").start()
        # Synchronous SMTP in either view: must never be used now.
        self.sync_main = mock.patch(
            "api.dashboard.user.dash_user_views.send_template_mail"
        ).start()
        self.sync_launchpad = mock.patch(
            "api.launchpad.launchpad_views.send_template_mail"
        ).start()
        self.addCleanup(mock.patch.stopall)
        # Runs before stopall (cleanups are LIFO): no publish from this test
        # may still be running when the next one starts.
        self.addCleanup(self.drain)

    def drain(self):
        """Wait for the background thread to publish every handed-off email."""
        self.assertTrue(wait_for_pending_reset_mail(5), "reset mail still pending")

    def post(self, url, data, fmt="json"):
        return self.client.post(url, data, format=fmt)

    def queued(self):
        """(context, subject, template) of every email put on the queue."""
        self.drain()
        return [c.args for c in self.delay.call_args_list]


@override_settings(CACHES=NO_REDIS)
class MainForgotPasswordTests(_Base):
    MODELS = [User, ForgotPassword]

    def make_user(self, user_id="anu", email="anu@test.invalid", **extra):
        return User.objects.create(
            id=user_id, full_name=user_id, email=email, muid=f"{user_id}@mulearn", **extra
        )

    def ask(self, value):
        return self.post(MAIN_URL, {"emailOrMuid": value})

    # --- same answer for everybody -----------------------------------------

    def test_unknown_email_gets_generic_answer_and_nothing_happens(self):
        response = self.ask("nobody@test.invalid")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["message"]["general"], [GENERIC])
        self.assertFalse(ForgotPassword.objects.exists())
        self.assertEqual(self.queued(), [])

    def test_unknown_muid_gets_generic_answer(self):
        response = self.ask("nobody@mulearn")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["message"]["general"], [GENERIC])
        self.assertEqual(self.queued(), [])

    def test_known_and_unknown_answers_are_identical(self):
        self.make_user()
        known_email = self.ask("anu@test.invalid")
        known_muid = self.ask("anu@mulearn")
        unknown = self.ask("nobody@test.invalid")
        self.assertEqual(known_email.status_code, unknown.status_code)
        self.assertEqual(known_muid.status_code, unknown.status_code)
        self.assertEqual(_body(known_email), _body(unknown))
        self.assertEqual(_body(known_muid), _body(unknown))
        self.assertEqual(known_email.content, unknown.content)

    def test_known_email_creates_token_and_queues_mail(self):
        user = self.make_user()
        before = timezone.now()
        self.ask("anu@test.invalid")
        row = ForgotPassword.objects.get()
        self.assertEqual(row.user_id, user.id)
        uuid.UUID(str(row.id))  # still a UUID token
        # 15 minutes, as before
        self.assertAlmostEqual(
            (row.expiry - row.created_at).total_seconds(), 900, delta=1
        )
        self.assertGreaterEqual(row.created_at, before - timedelta(seconds=1))
        [(context, subject, template)] = self.queued()
        self.assertEqual(context, {"email": "anu@test.invalid", "token": str(row.id)})
        self.assertIsInstance(context["token"], str)  # JSON-safe for Celery
        self.assertEqual(subject, "Password Reset Requested")
        self.assertEqual(template, ["forgot_password.html"])
        self.sync_main.assert_not_called()

    def test_known_muid_sends_to_the_accounts_email(self):
        self.make_user()
        self.ask("anu@mulearn")
        [(context, _, _)] = self.queued()
        self.assertEqual(context["email"], "anu@test.invalid")

    def test_input_is_trimmed(self):
        self.make_user()
        response = self.ask("  anu@test.invalid \n")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.queued()), 1)

    def test_suspended_user_gets_generic_answer_and_no_mail(self):
        admin = self.make_user("admin", "admin@test.invalid")
        self.make_user(suspended_at=timezone.now(), suspended_by=admin)
        response = self.ask("anu@test.invalid")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["message"]["general"], [GENERIC])
        self.assertFalse(ForgotPassword.objects.exists())
        self.assertEqual(self.queued(), [])

    def test_user_without_email_gets_generic_answer_and_no_mail(self):
        self.make_user(email="")
        response = self.ask("anu@mulearn")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["message"]["general"], [GENERIC])
        self.assertFalse(ForgotPassword.objects.exists())
        self.assertEqual(self.queued(), [])

    def test_mail_waits_for_the_commit(self):
        """The mail is queued only once the token row is committed, so the
        worker never looks for a token that isn't saved yet."""
        self.make_user()
        from django.db import transaction

        with mock.patch.object(transaction, "on_commit") as on_commit:
            self.ask("anu@test.invalid")
        on_commit.assert_called_once()
        self.assertEqual(self.queued(), [])  # nothing sent until commit

    # --- per-account cap ---------------------------------------------------

    def test_fourth_request_in_an_hour_sends_nothing_but_answers_the_same(self):
        self.make_user()
        answers = [self.ask("anu@test.invalid") for _ in range(4)]
        self.assertEqual(len(self.queued()), 3)
        self.assertEqual(ForgotPassword.objects.count(), 3)
        self.assertEqual({a.status_code for a in answers}, {200})
        self.assertEqual(len({a.content for a in answers}), 1)

    def test_email_and_muid_count_as_one_account(self):
        self.make_user()
        for value in ("anu@test.invalid", "anu@mulearn", "anu@test.invalid", "anu@mulearn"):
            self.ask(value)
        self.assertEqual(len(self.queued()), 3)

    def test_cap_is_per_account(self):
        self.make_user()
        self.make_user("ben", "ben@test.invalid")
        for _ in range(4):
            self.ask("anu@test.invalid")
        self.ask("ben@test.invalid")
        emails = [c[0]["email"] for c in self.queued()]
        self.assertEqual(emails.count("anu@test.invalid"), 3)
        self.assertEqual(emails.count("ben@test.invalid"), 1)

    def _clock(self):
        """Patch the clock the cache uses for expiry; returns a setter for
        how many seconds to move it forward."""
        real_time = time.time
        offset = {"seconds": 0.0}
        patcher = mock.patch("time.time", side_effect=lambda: real_time() + offset["seconds"])
        patcher.start()
        self.addCleanup(patcher.stop)
        return lambda seconds: offset.__setitem__("seconds", seconds)

    def test_cap_window_expires_one_hour_after_the_first_request(self):
        """The counter really expires (no cache.clear()): if it were stored
        forever or with the wrong timeout, the user could never reset again."""
        self.make_user()
        move_clock = self._clock()
        for _ in range(4):
            self.ask("anu@test.invalid")
        self.assertEqual(len(self.queued()), 3)

        move_clock(59 * 60)  # still inside the hour
        self.ask("anu@test.invalid")
        self.assertEqual(len(self.queued()), 3)

        # One hour after the FIRST request; the capped requests since then
        # did not push the window back.
        move_clock(60 * 60 + 5)
        self.ask("anu@test.invalid")
        self.assertEqual(len(self.queued()), 4)

    def test_new_window_has_its_own_three(self):
        self.make_user()
        move_clock = self._clock()
        for _ in range(3):
            self.ask("anu@test.invalid")
        move_clock(60 * 60 + 5)
        for _ in range(4):
            self.ask("anu@test.invalid")
        self.assertEqual(len(self.queued()), 6)  # 3 + 3, the 4th of the new hour capped

    def test_capped_request_is_logged_without_the_email(self):
        user = self.make_user()
        for _ in range(3):
            self.ask("anu@test.invalid")
        with self.assertLogs("security", level="WARNING") as logs:
            self.ask("anu@test.invalid")
        text = "\n".join(logs.output)
        self.assertIn("password_reset_capped", text)
        self.assertIn(str(user.id), text)
        self.assertNotIn("anu@test.invalid", text)

    def test_cache_down_fails_open(self):
        self.make_user()
        with mock.patch("django.core.cache.cache.incr", side_effect=ConnectionError("down")), \
                self.assertLogs("security", level="WARNING") as logs:
            response = self.ask("anu@test.invalid")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.queued()), 1)
        self.assertIn("password_reset_cap_unavailable", "\n".join(logs.output))

    # --- queue failures ----------------------------------------------------

    def test_broker_down_still_answers_generic_and_logs_without_secrets(self):
        self.make_user()
        self.delay.side_effect = ConnectionError("broker down")
        with self.assertLogs("security", level="ERROR") as logs:
            response = self.ask("anu@test.invalid")
            self.drain()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["message"]["general"], [GENERIC])
        text = "\n".join(logs.output)
        self.assertIn("password_reset_mail_queue_failed", text)
        self.assertNotIn("anu@test.invalid", text)
        self.assertNotIn(str(ForgotPassword.objects.get().id), text)

    def test_slow_broker_does_not_slow_the_answer(self):
        """Review finding on #3593: publishing to Redis inside the request
        made a real account slower than an unknown one when the broker was
        slow or down. The request must not wait for the publish at all."""
        self.make_user()
        self.delay.side_effect = lambda *a, **k: time.sleep(1.5)
        start = time.perf_counter()
        known = self.ask("anu@test.invalid")
        known_seconds = time.perf_counter() - start
        start = time.perf_counter()
        unknown = self.ask("nobody@test.invalid")
        unknown_seconds = time.perf_counter() - start
        self.assertEqual(known.content, unknown.content)
        self.assertLess(known_seconds, 0.75, "the request waited for the broker")
        self.assertLess(unknown_seconds, 0.75)
        self.assertEqual(len(self.queued()), 1)  # still sent, just later

    def test_mail_is_published_off_the_request_thread(self):
        self.make_user()
        threads = []
        self.delay.side_effect = lambda *a, **k: threads.append(threading.current_thread())
        self.ask("anu@test.invalid")
        self.drain()
        self.assertEqual(len(threads), 1)
        self.assertIsNot(threads[0], threading.current_thread())

    def test_too_many_waiting_mails_are_dropped_and_logged(self):
        """A flood while the broker hangs can't pile up without limit."""
        self.make_user()
        self.make_user("ben", "ben@test.invalid")
        release = threading.Event()
        self.addCleanup(release.set)
        self.delay.side_effect = lambda *a, **k: release.wait(5)
        with mock.patch("utils.password_reset.MAX_PENDING_RESET_MAILS", 1), \
                self.assertLogs("security", level="ERROR") as logs:
            first = self.ask("anu@test.invalid")   # held by the hung broker
            second = self.ask("ben@test.invalid")  # no room: dropped
        release.set()
        self.assertEqual(first.content, second.content)
        self.assertEqual([c[0]["email"] for c in self.queued()], ["anu@test.invalid"])
        text = "\n".join(logs.output)
        self.assertIn("password_reset_mail_dropped", text)
        self.assertNotIn("ben@test.invalid", text)

    def test_closed_publisher_is_logged_not_raised(self):
        self.make_user()
        with mock.patch("utils.password_reset._publisher.submit",
                        side_effect=RuntimeError("cannot schedule new futures after shutdown")), \
                self.assertLogs("security", level="ERROR") as logs:
            response = self.ask("anu@test.invalid")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["message"]["general"], [GENERIC])
        self.assertIn("password_reset_mail_queue_failed", "\n".join(logs.output))
        self.assertTrue(wait_for_pending_reset_mail(1))  # its slot was given back

    # --- bad input: 400, never 500, never an account hint --------------------

    def test_bad_input_is_a_400(self):
        for value in (None, "", "   ", ["anu@test.invalid"], {"a": 1}, 5, "x" * 256):
            with self.subTest(value=value):
                data = {} if value is None else {"emailOrMuid": value}
                response = self.post(MAIN_URL, data)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    response.json()["message"]["general"], ["emailOrMuid is required"]
                )
        self.assertEqual(self.queued(), [])

    def test_form_encoded_body_works(self):
        self.make_user()
        response = self.post(MAIN_URL, {"emailOrMuid": "anu@test.invalid"}, fmt="multipart")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.queued()), 1)

    def test_no_login_needed(self):
        """Still public (P1.2 label) and the label says what is left to do."""
        from api.dashboard.user.dash_user_views import ForgotPasswordAPI

        label = ForgotPasswordAPI.__dict__["_public_endpoint"]
        self.assertNotIn("P1.6", label.get("review") or "")


@override_settings(CACHES=NO_REDIS)
class LaunchpadForgotPasswordTests(_Base):
    MODELS = [User, LaunchpadCompanies, LaunchpadRecruiters]

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"LAUNCHPAD_FR_DOMAIN_NAME": FRONTEND})
        env.start()
        self.addCleanup(env.stop)

    def company(self, cid="c1", email="hr@acme.test.invalid", name="Acme"):
        return LaunchpadCompanies.objects.create(
            id=cid, name=name, poc_name="Poc", poc_role="HR", poc_email=email,
            poc_phone="0", username=f"user-{cid}", password="x",
        )

    def recruiter(self, rid="r1", email="rec@acme.test.invalid", company=None):
        return LaunchpadRecruiters.objects.create(
            id=rid, company=company or self.company(), name="Rec", email=email,
            phone="0", password="x",
        )

    def ask(self, email, user_type="company"):
        return self.post(LAUNCHPAD_URL, {"email": email, "user_type": user_type})

    def test_unknown_company_and_recruiter_get_generic_answer(self):
        for user_type in ("company", "recruiter"):
            with self.subTest(user_type=user_type):
                response = self.ask("nobody@test.invalid", user_type)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.json()["message"]["general"], [LAUNCHPAD_GENERIC]
                )
        self.assertEqual(self.queued(), [])

    def test_known_and_unknown_answers_are_identical(self):
        self.recruiter()
        for user_type, email in (("company", "hr@acme.test.invalid"),
                                 ("recruiter", "rec@acme.test.invalid")):
            with self.subTest(user_type=user_type):
                known = self.ask(email, user_type)
                unknown = self.ask("nobody@test.invalid", user_type)
                self.assertEqual(known.status_code, unknown.status_code)
                self.assertEqual(known.content, unknown.content)

    def test_known_company_saves_token_and_queues_mail(self):
        self.company()
        self.ask("hr@acme.test.invalid")
        row = LaunchpadCompanies.objects.get()
        self.assertTrue(row.reset_token)
        self.assertAlmostEqual(
            (row.reset_token_expires - timezone.now()).total_seconds(), 3600, delta=30
        )
        [(context, subject, template)] = self.queued()
        self.assertEqual(context["email"], "hr@acme.test.invalid")
        self.assertEqual(context["full_name"], "Acme")
        self.assertEqual(
            context["reset_link"],
            f"{FRONTEND}/reset-password?token={row.reset_token}&type=company",
        )
        self.assertEqual(context["expires_in"], "1 hour")
        self.assertEqual(subject, "Password Reset - MuLearn Launchpad")
        self.assertEqual(template, ["launchpad-password-reset.html"])
        self.sync_launchpad.assert_not_called()

    def test_known_recruiter_saves_token_and_queues_mail(self):
        self.recruiter()
        self.ask("rec@acme.test.invalid", "recruiter")
        row = LaunchpadRecruiters.objects.get()
        self.assertTrue(row.reset_token)
        [(context, _, _)] = self.queued()
        self.assertEqual(context["email"], "rec@acme.test.invalid")
        self.assertEqual(context["full_name"], "Rec")
        self.assertTrue(context["reset_link"].endswith(f"token={row.reset_token}&type=recruiter"))
        # The recruiter's company is not touched.
        self.assertIsNone(LaunchpadCompanies.objects.get().reset_token)

    def test_company_type_does_not_reset_a_recruiter_with_that_email(self):
        self.recruiter()
        self.ask("rec@acme.test.invalid", "company")
        self.assertEqual(self.queued(), [])
        self.assertIsNone(LaunchpadRecruiters.objects.get().reset_token)

    def test_two_companies_with_one_email_do_not_crash(self):
        self.company("c1", name="Acme")
        self.company("c2", name="Acme Two")
        response = self.ask("hr@acme.test.invalid")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["message"]["general"], [LAUNCHPAD_GENERIC])
        self.assertEqual(len(self.queued()), 1)

    def test_bad_format_is_a_400(self):
        for data in ({"email": "not-an-email", "user_type": "company"},
                     {"email": "hr@acme.test.invalid", "user_type": "admin"},
                     {"user_type": "company"},
                     {"email": "hr@acme.test.invalid"}):
            with self.subTest(data=data):
                response = self.post(LAUNCHPAD_URL, data)
                self.assertEqual(response.status_code, 400)
                text = response.content.decode()
                self.assertNotIn("No company found", text)
                self.assertNotIn("No recruiter found", text)

    def test_mail_queue_failure_still_answers_generic(self):
        self.company()
        self.delay.side_effect = ConnectionError("broker down")
        with self.assertLogs("security", level="ERROR"):
            response = self.ask("hr@acme.test.invalid")
            self.drain()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["message"]["general"], [LAUNCHPAD_GENERIC])

    def test_sync_mail_failure_no_longer_leaks(self):
        """The old "Failed to send reset email" only happened for real accounts."""
        self.company()
        self.sync_launchpad.side_effect = RuntimeError("smtp down")
        response = self.ask("hr@acme.test.invalid")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Failed to send", response.content.decode())

    def test_missing_frontend_setting_is_not_an_account_hint(self):
        self.company()
        with mock.patch.dict(os.environ, {"LAUNCHPAD_FR_DOMAIN_NAME": ""}), \
                self.assertLogs("security", level="ERROR") as logs:
            known = self.ask("hr@acme.test.invalid")
            unknown = self.ask("nobody@test.invalid")
        self.assertEqual(known.status_code, 200)
        self.assertEqual(known.content, unknown.content)
        self.assertEqual(self.queued(), [])
        self.assertIsNone(LaunchpadCompanies.objects.get().reset_token)
        self.assertIn("launchpad_reset_domain_missing", "\n".join(logs.output))

    def test_cap_three_per_hour_per_account(self):
        self.recruiter()
        answers = [self.ask("hr@acme.test.invalid") for _ in range(4)]
        answers += [self.ask("rec@acme.test.invalid", "recruiter") for _ in range(4)]
        self.assertEqual(len(self.queued()), 6)  # 3 company + 3 recruiter
        self.assertEqual({a.status_code for a in answers}, {200})

    def test_capped_request_keeps_the_last_sent_token_valid(self):
        self.company()
        for _ in range(3):
            self.ask("hr@acme.test.invalid")
        last_token = LaunchpadCompanies.objects.get().reset_token
        self.ask("hr@acme.test.invalid")
        self.assertEqual(LaunchpadCompanies.objects.get().reset_token, last_token)

    def test_logs_never_hold_the_email_or_token(self):
        self.company()
        with self.assertLogs("security", level="DEBUG") as logs:
            for _ in range(4):
                self.ask("hr@acme.test.invalid")
            self.drain()
        text = "\n".join(logs.output)
        self.assertNotIn("hr@acme.test.invalid", text)
        self.assertNotIn(LaunchpadCompanies.objects.get().reset_token, text)


@override_settings(CACHES=NO_REDIS)
class MuFifaRouteTests(UnmanagedDbTestCase):
    MODELS = [User]

    def test_verify_task_route_is_gone(self):
        User.objects.create(id="anu", full_name="anu", email="anu@test.invalid", muid="anu@mulearn")
        for params in ({"muid": "anu@mulearn", "email": "anu@test.invalid"},
                       {"muid": "anu@mulearn", "email": "wrong@test.invalid"}):
            with self.subTest(params=params):
                response = APIClient().get(MUFIFA_URL, params)
                self.assertEqual(response.status_code, 404)

    def test_view_is_no_longer_labelled_public(self):
        from api.integrations.mulearn_api.views import ExternalTaskVerificationAPI

        self.assertNotIn("_public_endpoint", ExternalTaskVerificationAPI.__dict__)
