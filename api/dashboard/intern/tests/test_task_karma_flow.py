"""
The intern task flow end to end through the API, on real tables: create,
submit, send back, verify, return, appraise and revert, with every rule about
who may do what and when. Row locking itself needs MySQL and isn't covered here.
"""
import datetime
from datetime import timedelta

from rest_framework.test import APIClient

from db.intern import (
    InternDailyTimesheet, InternKarmaActivityLog, InternLeaveRequest, InternMonthlyReview, InternTask,
    InternTaskAppraisal, InternTeam, UserInternTeamLink,
)
from db.mentor import SystemActionLog
from db.notification import Notification
from db.task import KarmaActivityLog, TaskList, Wallet
from db.user import Role, UserRoleLink
from mu_celery.intern_cron import intern_appraisal_overdue_cron, intern_task_deadline_cron
from utils.intern_task_karma import ist_date, overdue_before, week_of
from utils.tests.unmanaged_db import UnmanagedDbTestCase, bearer, make_user
from utils.utils import DateTimeUtils

INTERN, LEAD, ADMIN, APPRAISER = "Intern", "Intern Lead", "Admins", "Appraiser"
LOGIN_ANSWERS = dict(duration=2, size=1, learning=1, clarity=1, dependencies=1, risk=2, testing=1)  # 9: HIGH
LINK = "https://github.com/mulearn/pull/1"
MANAGE, OWN = "/api/v1/dashboard/manage-interns/", "/api/v1/dashboard/intern/"


class FlowCase(UnmanagedDbTestCase):
    MODELS = [
        InternTask, InternTaskAppraisal, InternKarmaActivityLog, InternLeaveRequest, InternMonthlyReview,
        InternDailyTimesheet, UserInternTeamLink, SystemActionLog, Notification, Wallet, KarmaActivityLog, TaskList,
        Role, UserRoleLink,
    ]

    def setUp(self):
        super().setUp()
        self.today = DateTimeUtils.get_ist_today()
        self.roles = {
            "system-admin": [], "arjun": [INTERN], "diya": [INTERN], "meera": [INTERN, LEAD], "ravi": [INTERN, LEAD],
            "anu": [APPRAISER], "binu": [APPRAISER], "admin": [ADMIN], "both": [ADMIN, APPRAISER],
        }
        for name, roles in self.roles.items():
            make_user(name, {role: True for role in roles})
        self.team = InternTeam.objects.create(id="fe", name="Frontend", code="FE", created_by_id="admin", updated_by_id="admin")
        self.other = InternTeam.objects.create(id="be", name="Backend", code="BE", created_by_id="admin", updated_by_id="admin")
        for name, team in (("arjun", "fe"), ("diya", "fe"), ("meera", "fe"), ("ravi", "be")):
            UserInternTeamLink.objects.create(
                user_id=name, team_id=team, join_date=self.today - timedelta(days=90),
                end_date=self.today + timedelta(days=90), created_by_id="admin", updated_by_id="admin",
            )

    # ---- helpers

    def call(self, who, method, path, data=None, ok=True):
        client = APIClient(HTTP_AUTHORIZATION=bearer(who, self.roles[who]))
        response = getattr(client, method)(path, data, **({} if method == "get" else {"format": "json"}))
        body = response.json()
        self.assertEqual(response.status_code == 200, ok, (response.status_code, body))
        return body["response"] if ok else str(body)

    def forbidden(self, who, path, data, says):
        """Refused because of who is asking, so 403 and not 400."""
        response = APIClient(HTTP_AUTHORIZATION=bearer(who, self.roles[who])).post(path, data, format="json")
        self.assertEqual(response.status_code, 403, response.json())
        self.assertIn(says, str(response.json()))

    def refused(self, who, method, path, data=None, says=""):
        text = self.call(who, method, path, data, ok=False)
        self.assertIn(says, text)
        return text

    def payload(self, **changes):
        return {
            "title": "Login page with OTP", "description": "Build it", "assigned_to": "arjun",
            "category": "Dev", "deadline": self.today.isoformat(), "hashtag": "#intern-fe-login",
            "acceptance_criteria": "OTP works", "complexity_answers": LOGIN_ANSWERS, **changes,
        }

    def create(self, late=0, who="meera", **changes):
        """A task created through the API; `late` moves its deadline that many days back."""
        known = list(InternTask.objects.values_list("id", flat=True))
        self.call(who, "post", f"{MANAGE}tasks/", self.payload(**changes))
        task = InternTask.objects.exclude(id__in=known).get()
        if late:
            InternTask.objects.filter(id=task.id).update(deadline=self.today - timedelta(days=late))
        return task.id

    def submit(self, task_id, who="arjun", ok=True, **data):
        data = {"status": "WAITING_FOR_REVIEW", "output_link": LINK, **data}
        return self.call(who, "patch", f"{OWN}tasks/{task_id}/submit/", data, ok=ok)

    def verify(self, task_id, who="meera", ok=True, **data):
        return self.call(who, "post", f"{MANAGE}tasks/{task_id}/verify/", data, ok=ok)

    def verified(self, late=0, decision="NOT_ACCEPTED", rating=None, **changes):
        task_id = self.create(late=late, **changes)
        self.submit(task_id, **({"late_reason": "Power cut"} if late else {}))
        self.verify(task_id, **({"late_reason_status": decision} if late else {}), **({"suggested_rating": rating} if rating else {}))
        return task_id

    def approve(self, task_id, who="anu", ok=True, **data):
        return self.call(who, "post", f"{MANAGE}appraisal/{task_id}/approve/", {"rating": "GOOD", **data}, ok=ok)

    def row(self, task_id):
        return InternTask.objects.get(id=task_id)

    def wallet(self, who="arjun"):
        wallet = Wallet.objects.filter(user_id=who).first()
        return wallet.karma if wallet else 0

    def notes(self, who, kind):
        return Notification.objects.filter(user_id=who, type=kind).count()


class EndToEnd(FlowCase):
    def test_the_example_from_the_plan(self):
        task_id = self.create(late=3)
        self.assertEqual(self.row(task_id).complexity, "HIGH")
        self.assertIn("late_reason", self.submit(task_id, ok=False))
        self.assertIsNone(self.row(task_id).submitted_at)
        self.submit(task_id, late_reason="Power cut")
        first = self.row(task_id).submitted_at

        self.call("meera", "post", f"{MANAGE}tasks/{task_id}/send-back/", {"note": "Handle wrong OTP"})
        task = self.row(task_id)
        self.assertEqual((task.status, task.remark, task.submitted_at), ("IN_PROGRESS", "Handle wrong OTP", first))
        self.submit(task_id, status="COMPLETED")
        self.assertEqual((self.row(task_id).submitted_at, self.row(task_id).late_reason), (first, "Power cut"))

        self.assertIn("late", self.verify(task_id, ok=False))
        self.verify(task_id, late_reason_status="NOT_ACCEPTED", comment="Clean code")
        self.assertEqual(self.wallet(), 0)

        self.call("anu", "post", f"{MANAGE}appraisal/{task_id}/return/", {"note": "Tests missing"})
        task = self.row(task_id)
        self.assertEqual((task.is_verified, task.appraisal_status, task.appraisal_note), (False, "RETURNED", "Tests missing"))
        self.assertEqual(self.notes("meera", "INTERN_TASK_RETURNED"), 1)
        self.verify(task_id, late_reason_status="NOT_ACCEPTED")

        self.assertEqual(self.approve(task_id)["karma"], 112)
        self.assertEqual((self.wallet(), self.row(task_id).karma_awarded), (112, 112))
        self.assertEqual(self.notes("arjun", "KARMA_AWARDED"), 1)
        feed = self.call("arjun", "get", f"{OWN}overview/activity/")
        self.assertEqual((feed["data"][0]["karma"], feed["data"][0]["source"], feed["pending_appraisal"]), (112, "TASK_APPRAISED", []))

        self.call("admin", "post", f"{MANAGE}appraisal/{task_id}/revert/", {"reason": "Wrong person"})
        self.assertEqual((self.wallet(), self.row(task_id).appraisal_status, self.row(task_id).karma_awarded), (0, "PENDING", 0))
        self.assertFalse(InternKarmaActivityLog.objects.filter(task_id=task_id).exists())
        self.assertEqual(InternTaskAppraisal.objects.get(task_id=task_id).status, "REVERTED")
        self.assertEqual(self.approve(task_id, who="binu")["karma"], 112)
        self.assertEqual(self.wallet(), 112)


class LeadCreatesAndEdits(FlowCase):
    def test_create_needs_the_questionnaire_and_criteria(self):
        for missing, says in (("complexity_answers", "complexity"), ("acceptance_criteria", "done looks like")):
            data = self.payload()
            del data[missing]
            self.refused("meera", "post", f"{MANAGE}tasks/", data, says)
        self.refused("meera", "post", f"{MANAGE}tasks/", self.payload(complexity="MEDIUM"), "reason")
        self.refused("meera", "post", f"{MANAGE}tasks/", self.payload(status="COMPLETED"), "Only the intern")
        # The score is worked out here, whatever the client sends.
        self.assertEqual(self.row(self.create(complexity_score=1)).complexity_score, 9)

    def test_questionnaire_is_served(self):
        self.assertEqual(self.call("meera", "get", f"{MANAGE}tasks/questionnaire/")["version"], 1)

    def test_edit_before_submission(self):
        task_id = self.create()
        path = f"{MANAGE}tasks/{task_id}/"
        self.call("meera", "patch", path, {"complexity": "MEDIUM", "complexity_override_reason": "Template exists"})
        self.assertEqual((self.row(task_id).complexity, self.row(task_id).suggested_complexity), ("MEDIUM", "HIGH"))
        # New answers without a level take the new suggestion.
        self.call("meera", "patch", path, {"complexity_answers": {**LOGIN_ANSWERS, "size": 3, "learning": 2}})
        self.assertEqual((self.row(task_id).complexity, self.row(task_id).complexity_score), ("CRITICAL", 12))
        self.refused("meera", "patch", path, {"acceptance_criteria": ""})
        self.refused("meera", "patch", path, {"status": "WAITING_FOR_REVIEW"}, "Only the intern")

    def test_deadline_moves_only_before_it_passes(self):
        task_id = self.create()
        path = f"{MANAGE}tasks/{task_id}/"
        for days in (3, 5):
            self.call("meera", "patch", path, {"deadline": (self.today + timedelta(days=days)).isoformat()})
        self.assertEqual(self.row(task_id).original_deadline, self.today)
        self.refused("meera", "patch", path, {"deadline": (self.today - timedelta(days=1)).isoformat()}, "past")
        InternTask.objects.filter(id=task_id).update(deadline=self.today - timedelta(days=1))
        self.refused("meera", "patch", path, {"deadline": (self.today + timedelta(days=9)).isoformat()}, "has passed")
        # A form that sends the same deadline again is fine.
        self.call("meera", "patch", path, {"deadline": (self.today - timedelta(days=1)).isoformat(), "title": "New"})

    def test_locks_hold_after_a_send_back(self):
        task_id = self.create()
        self.submit(task_id)
        path = f"{MANAGE}tasks/{task_id}/"
        for _ in range(2):
            for change in (
                {"deadline": (self.today + timedelta(days=9)).isoformat()}, {"acceptance_criteria": "Less"},
                {"complexity_answers": {**LOGIN_ANSWERS, "size": 3}},
                {"complexity": "CRITICAL", "complexity_override_reason": "x"},
            ):
                self.refused("meera", "patch", path, change, "after the task was submitted")
            self.call("meera", "patch", path, {"title": "T"})
            if self.row(task_id).status != "IN_PROGRESS":
                self.refused("meera", "patch", path, {"status": "NOT_STARTED"}, "send back")
                self.refused("meera", "patch", path, {"assigned_to": "diya"}, "reassigned")
                self.call("meera", "post", f"{path}send-back/", {"note": "Fix"})

    def test_reassign_after_send_back_starts_clean(self):
        task_id = self.create(late=2)
        self.submit(task_id, late_reason="Sick")
        self.call("meera", "post", f"{MANAGE}tasks/{task_id}/send-back/", {"note": "Fix"})
        path = f"{MANAGE}tasks/{task_id}/"
        self.refused("meera", "patch", path, {"assigned_to": "diya"}, "new one")
        self.call("meera", "patch", path, {"assigned_to": "diya", "deadline": self.today.isoformat()})
        task = self.row(task_id)
        self.assertEqual(
            (task.assigned_to_id, task.status, task.submitted_at, task.output_link, task.late_reason, task.original_deadline, task.remark),
            ("diya", "NOT_STARTED", None, None, None, None, None),
        )
        self.submit(task_id, who="diya")
        self.assertIsNone(self.row(task_id).late_reason)

    def test_reassigning_an_overdue_task_does_not_pass_on_the_old_progress(self):
        task_id = self.create(late=2)
        InternTask.objects.filter(id=task_id).update(status="OVERDUE", output_link=LINK, remark="Hurry")
        # The edit form sends every field again, the old status included.
        self.call("meera", "patch", f"{MANAGE}tasks/{task_id}/", {
            "assigned_to": "diya", "deadline": self.today.isoformat(), "status": "OVERDUE", "remark": "For Diya"})
        task = self.row(task_id)
        self.assertEqual((task.status, task.output_link, task.remark), ("NOT_STARTED", None, "For Diya"))

    def test_verified_task_cannot_be_changed_back_by_a_lead(self):
        """The old PATCH took karma back when a Lead changed the status."""
        task_id = self.verified()
        path = f"{MANAGE}tasks/{task_id}/"
        for _ in range(2):
            for change in ({"status": "IN_PROGRESS"}, {"is_verified": False}):
                self.refused("meera", "patch", path, change, "Appraiser")
                self.refused("admin", "patch", path, change, "Appraiser")
            self.refused("meera", "patch", path, {"assigned_to": "diya"}, "reassigned")
            self.refused("meera", "delete", path, says="verified")
            if self.row(task_id).appraisal_status == "PENDING":
                self.approve(task_id)
        self.assertEqual(self.wallet(), 150)

    def test_appraised_history_blocks_delete(self):
        task_id = self.verified()
        self.approve(task_id)
        self.call("admin", "post", f"{MANAGE}appraisal/{task_id}/revert/", {"reason": "x"})
        self.call("anu", "post", f"{MANAGE}appraisal/{task_id}/return/", {"note": "x"})
        self.refused("meera", "delete", f"{MANAGE}tasks/{task_id}/", says="appraised")
        self.call("meera", "delete", f"{MANAGE}tasks/{self.create()}/")

    def test_task_verified_before_appraisals_can_still_be_unverified(self):
        task_id = self.create()
        InternTask.objects.filter(id=task_id).update(
            is_verified=True, verified_by_id="meera", status="COMPLETED", karma_awarded=40, questionnaire_version=None)
        InternKarmaActivityLog.objects.create(
            user_id="arjun", karma=40, task_id=task_id, hashtag="#x", source="TASK_VERIFIED",
            created_by_id="meera", updated_by_id="meera")
        Wallet.objects.create(user_id="arjun", karma=40, created_by_id="meera", updated_by_id="meera")
        self.call("meera", "patch", f"{MANAGE}tasks/{task_id}/", {"status": "IN_PROGRESS"})
        self.assertEqual((self.wallet(), self.row(task_id).is_verified), (0, False))


class InternSubmits(FlowCase):
    def test_a_link_is_needed_for_both_submitted_statuses(self):
        task_id = self.create()
        for status in ("WAITING_FOR_REVIEW", "COMPLETED"):
            for link in ("", "javascript:alert(1)", "not a link"):
                self.submit(task_id, ok=False, status=status, output_link=link)
        self.assertEqual(self.row(task_id).status, "NOT_STARTED")

    def test_cannot_withdraw_but_can_update_the_link(self):
        task_id = self.create()
        self.submit(task_id)
        self.assertIn("already submitted", self.submit(task_id, ok=False, status="IN_PROGRESS"))
        self.submit(task_id, output_link=LINK + "2")
        self.assertEqual(self.row(task_id).output_link, LINK + "2")
        self.verify(task_id)
        self.submit(task_id, ok=False, output_link=LINK)
        self.submit(self.create(), who="diya", ok=False)

    def test_approved_leave_removes_late_days_but_old_wfh_does_not(self):
        def leave(kind, status="APPROVED"):
            InternLeaveRequest.objects.all().delete()
            InternLeaveRequest.objects.create(
                user_id="arjun", team_id="fe", leave_type=kind, status=status, reason="x", duration_days=2,
                start_date=self.today - timedelta(days=1), end_date=self.today, created_by_id="arjun", updated_by_id="arjun")
        task_id = self.create(late=2)
        for kind, status in (("WFH", "APPROVED"), ("SICK", "PENDING")):
            leave(kind, status)
            self.assertIn("late_reason", self.submit(task_id, ok=False))
        leave("SICK")
        self.submit(task_id)
        self.assertEqual(self.call("arjun", "get", f"{OWN}tasks/{task_id}/detail/")["days_late"], 0)

    def test_wfh_is_gone_from_leave(self):
        balance = self.call("arjun", "get", f"{OWN}leave/balance/")
        self.assertEqual(set(balance), {"SICK", "CASUAL", "EMERGENCY"})
        self.refused("arjun", "post", f"{OWN}leave/", {
            "leave_type": "WFH", "start_date": self.today.isoformat(), "end_date": self.today.isoformat(), "reason": "x" * 40,
        }, "leave_type")

    def timesheet(self, task_id, status, ok=True):
        return self.call("arjun", "post", f"{OWN}timesheets/", {
            "entry_date": self.today.isoformat(), "description": "Worked on the login page all day long", "hours": 6,
            "task": [{"task_id": task_id, "status": status}],
        }, ok=ok)

    def test_timesheet_cannot_skip_the_link_or_the_late_reason(self):
        self.assertIn("output_link", self.timesheet(self.create(), "WAITING_FOR_REVIEW", ok=False))
        late = self.create(late=1)
        InternTask.objects.filter(id=late).update(output_link=LINK)
        self.assertIn("Tasks page", self.timesheet(late, "COMPLETED", ok=False))
        on_time = self.create()
        InternTask.objects.filter(id=on_time).update(output_link=LINK)
        self.timesheet(on_time, "COMPLETED")
        self.assertIsNotNone(self.row(on_time).submitted_at)

    def test_timesheet_leaves_a_submitted_task_alone(self):
        task_id = self.create()
        self.submit(task_id)
        self.timesheet(task_id, "IN_PROGRESS")
        self.assertEqual(self.row(task_id).status, "WAITING_FOR_REVIEW")
        sheet = InternDailyTimesheet.objects.get()
        for tasks in ([{"task_id": task_id, "status": "ON_HOLD"}], []):
            self.call("arjun", "patch", f"{OWN}timesheets/{sheet.id}/", {"task": tasks, "edit_reason": "Fixed the task list"})
            self.assertEqual(self.row(task_id).status, "WAITING_FOR_REVIEW")


class LeadReviews(FlowCase):
    def test_only_a_submitted_task_can_be_verified_or_sent_back(self):
        task_id = self.create()
        self.assertIn("submitted", self.verify(task_id, ok=False))
        self.refused("meera", "post", f"{MANAGE}tasks/{task_id}/send-back/", {"note": "x"}, "submitted")
        self.submit(task_id)
        self.refused("meera", "post", f"{MANAGE}tasks/{task_id}/send-back/", {"note": "  "}, "note")
        self.assertIn("calculated", self.verify(task_id, ok=False, karma_awarded=10))
        self.verify(task_id, ok=False, suggested_rating="SUPER")
        self.verify(task_id, ok=False, comment=["x"])
        self.verify(task_id, karma_awarded=0)
        self.assertIn("already verified", self.verify(task_id, ok=False))
        self.assertEqual(InternKarmaActivityLog.objects.count(), 0)

    def test_scope_and_own_tasks(self):
        task_id = self.create()
        self.submit(task_id)
        self.assertIn("not found", self.verify(task_id, who="ravi", ok=False))
        self.verify(task_id, who="arjun", ok=False)
        # An Admin who is also the assignee can't verify it either.
        self.roles["meera"].append(ADMIN)
        UserRoleLink.objects.create(user_id="meera", role=Role.objects.get(title=ADMIN), verified=True, created_by_id="admin")
        own = self.create(assigned_to="meera", who="admin")
        self.submit(own, who="meera")
        self.forbidden("meera", f"{MANAGE}tasks/{own}/verify/", {}, "own task")
        self.forbidden("meera", f"{MANAGE}tasks/{own}/send-back/", {"note": "x"}, "own task")

    def test_old_late_task_without_a_reason(self):
        task_id = self.create(late=5)
        InternTask.objects.filter(id=task_id).update(
            status="COMPLETED", output_link=LINK, submitted_at=DateTimeUtils.get_current_utc_time(), questionnaire_version=None)
        self.verify(task_id)
        self.assertEqual(self.row(task_id).late_reason_status, "NOT_ACCEPTED")
        # A task from the new flow has no reason only if leave was cancelled later: nothing to accept.
        InternTask.objects.filter(id=task_id).update(is_verified=False, appraisal_status=None, questionnaire_version=1)
        self.verify(task_id, ok=False, late_reason_status="ACCEPTED")


class SubmittedBeforeTheUpgrade(FlowCase):
    """Tasks handed in before submitted_at existed: the review delay isn't the intern's."""

    def old_submission(self, logged=None, status="COMPLETED", **fields):
        """Deadline 10 days ago, last changed by the Lead today, submission time not on the task."""
        task_id = self.create(late=10)
        SystemActionLog.objects.all().delete()
        InternTask.objects.filter(id=task_id).update(
            status=status, output_link=LINK, questionnaire_version=None, submitted_at=None, **fields)
        if logged is not None:
            for days_after, new_status in ((-3, "IN_PROGRESS"), (logged, status), (logged + 4, status)):
                log = SystemActionLog.objects.create(
                    action_type="INTERN_TASK_UPDATE", actor_user_id="arjun", entity_name="intern_task",
                    entity_id=task_id, new_data={"status": new_status})
                SystemActionLog.objects.filter(id=log.id).update(
                    created_at=DateTimeUtils.get_current_utc_time() - timedelta(days=10 - days_after))
        return task_id

    def days(self, task_id):
        return self.call("meera", "get", f"{MANAGE}tasks/{task_id}/")["days_late"]

    def test_verify_uses_the_logged_submission(self):
        on_time, late = self.old_submission(logged=0), self.old_submission(logged=2)
        for task_id, days in ((on_time, 0), (late, 2)):
            self.verify(task_id)
            self.assertEqual(self.days(task_id), days)

    def test_without_a_log_it_is_not_late(self):
        task_id = self.old_submission()
        self.verify(task_id)
        task = self.row(task_id)
        self.assertEqual(ist_date(task.submitted_at), task.deadline)
        self.assertEqual(self.approve(task_id, complexity="HIGH")["karma"], 150)

    def test_send_back_and_a_new_link_keep_the_first_submission(self):
        task_id = self.old_submission(logged=0)
        self.submit(task_id, output_link=LINK + "2")
        self.assertEqual(self.days(task_id), 0)
        other = self.old_submission(logged=0, status="WAITING_FOR_REVIEW")
        self.call("meera", "post", f"{MANAGE}tasks/{other}/send-back/", {"note": "x"})
        self.submit(other)
        self.assertEqual(self.days(other), 0)

    def test_unverifying_an_old_task_keeps_the_first_submission(self):
        task_id = self.old_submission(logged=0, is_verified=True, verified_by_id="meera")
        self.call("meera", "patch", f"{MANAGE}tasks/{task_id}/", {"status": "IN_PROGRESS"})
        self.submit(task_id)
        self.assertEqual(self.days(task_id), 0)


class Appraisal(FlowCase):
    def test_roles(self):
        task_id = self.verified()
        for who in ("arjun", "meera", "admin"):
            self.approve(task_id, who=who, ok=False)
        for who in ("arjun", "meera"):
            self.call(who, "get", f"{MANAGE}appraisal/", ok=False)
        self.approve(task_id)
        for who in ("anu", "meera"):
            self.call(who, "post", f"{MANAGE}appraisal/{task_id}/revert/", {"reason": "x"}, ok=False)
        self.assertEqual(self.wallet(), 150)

    def test_nobody_appraises_what_they_verified_or_own(self):
        task_id = self.create()
        self.submit(task_id)
        self.verify(task_id, who="both")
        self.forbidden("both", f"{MANAGE}appraisal/{task_id}/approve/", {"rating": "GOOD"}, "another Appraiser")
        self.forbidden("both", f"{MANAGE}appraisal/{task_id}/return/", {"note": "x"}, "another Appraiser")
        InternTask.objects.filter(id=task_id).update(assigned_to_id="anu")
        self.forbidden("anu", f"{MANAGE}appraisal/{task_id}/approve/", {"rating": "GOOD"}, "own task")

    def test_only_once(self):
        task_id = self.verified()
        self.approve(task_id)
        self.assertIn("isn't waiting", self.approve(task_id, who="binu", ok=False))
        self.refused("binu", "post", f"{MANAGE}appraisal/{task_id}/return/", {"note": "x"}, "isn't waiting")
        self.assertEqual((self.wallet(), InternKarmaActivityLog.objects.count()), (150, 1))
        self.call("admin", "post", f"{MANAGE}appraisal/{task_id}/revert/", {"reason": "x"})
        self.refused("admin", "post", f"{MANAGE}appraisal/{task_id}/revert/", {"reason": "x"}, "Only an appraised")
        self.assertEqual(self.wallet(), 0)

    def test_adjusting_needs_a_reason_and_tells_the_lead(self):
        task_id = self.verified(late=3, rating="EXCELLENT")
        for change in ({}, {"rating": "EXCELLENT", "complexity": "CRITICAL"}, {"rating": "EXCELLENT", "late_reason_status": "ACCEPTED"}):
            self.assertIn("reason", self.approve(task_id, ok=False, **change))
        result = self.approve(task_id, rating="EXCELLENT", complexity="CRITICAL", late_reason_status="ACCEPTED", reason="Bigger than it looks")
        self.assertEqual((result["karma"], result["is_adjusted"], result["late_cut"]), (300, True, 0))
        self.assertEqual(self.row(task_id).complexity, "HIGH")
        self.assertEqual(self.notes("meera", "INTERN_TASK_ADJUSTED"), 1)
        report = self.call("anu", "get", f"{MANAGE}appraisal/lead-report/")
        self.assertEqual([(r["lead"]["id"], r["appraised"], r["adjusted"], r["raised"], r["lowered"]) for r in report], [("meera", 1, 1, 1, 0)])

    def test_not_adjusted_keeps_quiet(self):
        result = self.approve(self.verified(rating="EXCELLENT"), rating="EXCELLENT", complexity="HIGH", reason="unused")
        self.assertEqual((result["karma"], result["is_adjusted"]), (180, False))
        self.assertIsNone(InternTaskAppraisal.objects.get().adjustment_reason)
        self.assertEqual(self.notes("meera", "INTERN_TASK_ADJUSTED"), 0)

    def test_leave_approved_after_verification_removes_the_cut(self):
        task_id = self.verified(late=2)
        InternLeaveRequest.objects.create(
            user_id="arjun", team_id="fe", leave_type="SICK", status="APPROVED", reason="x", duration_days=2,
            start_date=self.today - timedelta(days=1), end_date=self.today, created_by_id="arjun", updated_by_id="arjun")
        self.assertIn("isn't late", self.approve(task_id, ok=False, late_reason_status="ACCEPTED"))
        self.assertEqual(self.approve(task_id)["karma"], 150)

    def test_leave_cancelled_after_verification_needs_a_decision(self):
        task_id = self.verified()
        InternTask.objects.filter(id=task_id).update(deadline=self.today - timedelta(days=1))
        self.assertIn("accepted or not", self.approve(task_id, ok=False))
        # Without a reason from the intern the cut can't be waived, as for the Lead.
        self.assertIn("nothing to accept", self.approve(task_id, ok=False, late_reason_status="ACCEPTED"))
        self.assertEqual(self.approve(task_id, late_reason_status="NOT_ACCEPTED")["karma"], 135)

    def test_task_without_a_questionnaire_needs_a_complexity(self):
        task_id = self.verified()
        InternTask.objects.filter(id=task_id).update(questionnaire_version=None, complexity="LOW")
        self.assertIn("Choose the complexity", self.approve(task_id, ok=False))
        self.assertEqual(self.approve(task_id, complexity="LOW")["karma"], 50)

    def test_bulk_skips_flagged_tasks_and_goes_on(self):
        plain, second = self.verified(), self.verified()
        late, rated = self.verified(late=1), self.verified(rating="NEEDS_IMPROVEMENT")
        overridden = self.verified(complexity="MEDIUM", complexity_override_reason="Template")
        old = self.verified()
        InternTask.objects.filter(id=old).update(questionnaire_version=None)
        result = self.call("anu", "post", f"{MANAGE}appraisal/bulk-approve/", {
            "task_ids": [late, plain, plain, "missing", rated, overridden, old, second]})
        self.assertEqual([r["task_id"] for r in result["approved"]], [plain, second])
        self.assertEqual({r["task_id"] for r in result["skipped"]}, {late, "missing", rated, overridden, old})
        self.assertEqual(self.wallet(), 300)
        for bad in ([], "x", [1], None, [str(i) for i in range(101)]):
            self.call("anu", "post", f"{MANAGE}appraisal/bulk-approve/", {"task_ids": bad}, ok=False)

    def test_queue(self):
        plain = self.verified()
        late = self.verified(late=4)
        self.approve(self.verified())
        # A task whose intern has left stays in the queue.
        UserInternTeamLink.objects.filter(user_id="arjun").update(is_current=False)
        queue = self.call("anu", "get", f"{MANAGE}appraisal/")["data"]
        self.assertEqual({row["id"] for row in queue}, {plain, late})
        by_id = {row["id"]: row for row in queue}
        self.assertEqual((by_id[plain]["flags"], by_id[late]["flags"]), ([], ["LATE"]))
        self.assertEqual((by_id[plain]["pending_karma"], by_id[late]["pending_karma"]), (150, 112))
        self.assertEqual(by_id[plain]["week_total"], {"appraised_tasks": 1, "karma": 150, "pending_tasks": 2})
        self.assertTrue(by_id[plain]["can_appraise"])
        self.assertFalse(self.call("admin", "get", f"{MANAGE}appraisal/")["data"][0]["can_appraise"])
        year, month, week = week_of(ist_date(self.row(plain).submitted_at))
        path = f"{MANAGE}appraisal/?year={year}&month={month}"
        self.assertEqual(len(self.call("anu", "get", f"{path}&week={week}")["data"]), 2)
        self.assertEqual(len(self.call("anu", "get", f"{path}&week={week % 4 + 1}")["data"]), 0)
        self.assertEqual(len(self.call("anu", "get", f"{MANAGE}appraisal/?status=APPROVED&muid=arjun@mulearn")["data"]), 1)
        for bad in ("month=5", "year=2026&week=1", "year=x", "year=2027&month=2&week=5", "status=RETURNED"):
            self.call("anu", "get", f"{MANAGE}appraisal/?{bad}", ok=False)

    def test_needs_another_appraiser(self):
        task_id = self.create()
        self.submit(task_id)
        self.verify(task_id, who="both")
        get = lambda: self.call("both", "get", f"{MANAGE}appraisal/")["data"][0]
        self.assertFalse(get()["needs_another_appraiser"])
        self.assertIn("another Appraiser", get()["blocked_reason"])
        UserRoleLink.objects.filter(user_id__in=["anu", "binu"]).delete()
        self.assertTrue(get()["needs_another_appraiser"])

    def test_returned_task_reaches_the_team_when_the_verifier_no_longer_leads(self):
        task_id = self.verified()
        InternTask.objects.filter(id=task_id).update(verified_by_id="ravi")  # leads another team
        self.call("anu", "post", f"{MANAGE}appraisal/{task_id}/return/", {"note": "x" * 1000})
        self.assertEqual((self.notes("ravi", "INTERN_TASK_RETURNED"), self.notes("meera", "INTERN_TASK_RETURNED")), (0, 1))
        self.assertLessEqual(len(Notification.objects.get(type="INTERN_TASK_RETURNED").description), 200)
        self.verify(task_id)
        UserRoleLink.objects.filter(user_id="meera").delete()
        self.call("anu", "post", f"{MANAGE}appraisal/{task_id}/return/", {"note": "x"})
        self.assertEqual(self.notes("admin", "INTERN_TASK_RETURNED"), 1)


class MonthlyReview(FlowCase):
    def test_approve_gives_ten_and_revert_takes_exactly_that_back(self):
        reviews = [InternMonthlyReview.objects.create(
            user_id="arjun", team_id="fe", year=2026, month=month, period_start=datetime.date(2026, month, 1),
            period_end=datetime.date(2026, month, 28), monthly_review="x", status="PENDING",
            created_by_id="arjun", updated_by_id="arjun") for month in (10, 11)]
        act = lambda review, action, **kw: self.call("meera", "patch", f"{MANAGE}reviews/monthly/{review.id}/review/", {"action": action}, **kw)
        for review in reviews:
            act(review, "approve")
        self.assertEqual(self.wallet(), 20)
        act(reviews[0], "revert")
        act(reviews[0], "revert", ok=False)
        self.assertEqual(self.wallet(), 10)
        review = InternMonthlyReview.objects.get(id=reviews[0].id)
        self.assertEqual((review.status, review.reviewed_by_id, review.reviewed_at), ("PENDING", None, None))
        self.assertEqual(str(InternKarmaActivityLog.objects.get().monthly_review_id), str(reviews[1].id))
        act(reviews[0], "reject")
        act(reviews[0], "revert", ok=False)
        self.assertEqual(self.wallet(), 10)

    def test_review_approved_before_the_change_gives_nothing_back(self):
        review = InternMonthlyReview.objects.create(
            user_id="arjun", team_id="fe", year=2026, month=9, period_start=datetime.date(2026, 9, 1),
            period_end=datetime.date(2026, 9, 30), monthly_review="x", status="APPROVED",
            created_by_id="arjun", updated_by_id="arjun")
        self.call("admin", "patch", f"{MANAGE}reviews/monthly/{review.id}/review/", {"action": "revert"})
        self.assertEqual(self.wallet(), 0)


class Crons(FlowCase):
    def test_the_worker_knows_every_intern_job(self):
        from django.conf import settings
        from mulearnbackend.celery import app
        jobs = {job["task"] for job in settings.CELERY_BEAT_SCHEDULE.values() if "intern_cron" in job["task"]}
        self.assertEqual(len(jobs), 5)
        self.assertIn("mu_celery.intern_cron", app.conf.include)
        self.assertLessEqual(jobs, set(app.tasks))

    def test_submitted_tasks_never_become_overdue(self):
        waiting, sent_back, plain = self.create(), self.create(), self.create()
        for task_id in (waiting, sent_back):
            self.submit(task_id)
        self.call("meera", "post", f"{MANAGE}tasks/{sent_back}/send-back/", {"note": "x"})
        InternTask.objects.update(deadline=self.today - timedelta(days=1))
        intern_task_deadline_cron()
        self.assertEqual([self.row(i).status for i in (waiting, sent_back, plain)], ["WAITING_FOR_REVIEW", "IN_PROGRESS", "OVERDUE"])

    def test_overdue_appraisals_remind_appraisers_once_a_day(self):
        task_id = self.verified()
        intern_appraisal_overdue_cron()
        self.assertEqual(self.notes("anu", "INTERN_APPRAISAL_OVERDUE"), 0)
        InternTask.objects.filter(id=task_id).update(submitted_at=overdue_before() - timedelta(seconds=1), verified_by_id="both")
        intern_appraisal_overdue_cron()
        self.assertEqual([self.notes(who, "INTERN_APPRAISAL_OVERDUE") for who in ("anu", "binu", "both", "admin")], [1, 1, 0, 0])
        self.assertEqual(self.call("admin", "get", f"{MANAGE}appraisal/overdue-count/"), {"pending": 1, "overdue": 1})
        row = self.call("anu", "get", f"{MANAGE}appraisal/")["data"][0]
        self.assertTrue(row["is_overdue"])
        self.assertLess(row["week"]["appraise_by"], self.today.isoformat())
