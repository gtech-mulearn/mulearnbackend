"""Tests for IG Lead task creation, Cluster Lead/Admin verification, and soft deletes.

Uses real tables in in-memory SQLite via UnmanagedDbTestCase and signed JWT
tokens via bearer() so CustomizePermission, serializers, transactions, and
visibility rules are exercised end-to-end.

Run with SQLite environment:
    DATABASE_ENGINE=django.db.backends.sqlite3 DATABASE_NAME=":memory:" \
    DATABASE_USER= DATABASE_PASSWORD= DATABASE_HOST= DATABASE_PORT= \
    python manage.py test api.dashboard.ig.tests.test_ig_tasks
"""
import uuid
from datetime import timedelta

from rest_framework.test import APIClient

import db.community_partner  # noqa: F401
from api.dashboard.events.serializers import EventDetailSerializer
from db.company import Company
from db.events import Event, EventConnection, EventInterest
from db.mentor import SystemActionLog
from db.notification import Notification
from db.organization import Organization, UserOrganizationLink
from db.skill import Skill, TaskSkillLink
from db.task import (
    Channel,
    InterestGroup,
    KarmaActivityLog,
    Level,
    TaskList,
    TaskType,
    UserIgLink,
)
from db.user import MentorApplication, MentorScopeGrant, Role, User, UserMentor, UserRoleLink
from utils.tests.unmanaged_db import UnmanagedDbTestCase, bearer, make_user
from utils.types import RoleType
from utils.utils import DateTimeUtils


class IGTaskVerificationTests(UnmanagedDbTestCase):
    MODELS = [
        User,
        Role,
        UserRoleLink,
        InterestGroup,
        UserIgLink,
        Channel,
        Level,
        TaskType,
        Organization,
        UserOrganizationLink,
        Skill,
        TaskSkillLink,
        TaskList,
        KarmaActivityLog,
        SystemActionLog,
        Notification,
        Company,
        UserMentor,
        MentorApplication,
        MentorScopeGrant,
        Event,
        EventConnection,
        EventInterest,
    ]

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.admin = make_user("admin", {RoleType.ADMIN.value: True})
        self.coder_cl = make_user("coder-cl", {RoleType.IG_CLUSTER_LEAD_ROLE("coder"): True})
        self.creative_cl = make_user("creative-cl", {RoleType.IG_CLUSTER_LEAD_ROLE("creative"): True})
        self.webdev_lead = make_user(
            "webdev-lead",
            {
                RoleType.IG_LEAD_ROLE("WEBDEV"): True,
                RoleType.MENTOR.value: True,  # verifies source=ig_lead vs mentor disambiguation
            },
        )
        self.webdev_colead = make_user(
            "webdev-colead",
            {RoleType.IG_LEAD_ROLE("WEBDEV"): True},
        )
        self.crd_lead = make_user("crd-lead", {RoleType.IG_LEAD_ROLE("CRD"): True})
        self.student = make_user("student", {RoleType.STUDENT.value: True})
        self.mentor_only = make_user("mentor-only", {RoleType.MENTOR.value: True})
        self.campus_lead = make_user("campus-lead", {RoleType.IG_CAMPUS_LEAD_ROLE("WEBDEV"): True})
        self.global_ig_lead = make_user("global-ig-lead", {RoleType.IG_LEAD.value: True})
        self.unverified_lead = make_user("unverified-lead", {RoleType.IG_LEAD_ROLE("WEBDEV"): False})

        self.webdev_ig = InterestGroup.objects.create(
            id=str(uuid.uuid4()),
            name="Web Development",
            code="WEBDEV",
            category="coder",
            status="active",
            created_by=self.admin,
            updated_by=self.admin,
        )
        self.crd_ig = InterestGroup.objects.create(
            id=str(uuid.uuid4()),
            name="Creative Design",
            code="CRD",
            category="creative",
            status="active",
            created_by=self.admin,
            updated_by=self.admin,
        )
        self.inactive_ig = InterestGroup.objects.create(
            id=str(uuid.uuid4()),
            name="Inactive IG",
            code="INACT",
            category="maker",
            status="inactive",
            created_by=self.admin,
            updated_by=self.admin,
        )
        Role.objects.create(
            id="role-INACT-lead",
            title=RoleType.IG_LEAD_ROLE("INACT"),
            updated_by=self.admin,
            created_by=self.admin,
        )
        UserRoleLink.objects.create(
            user=self.webdev_lead,
            role=Role.objects.get(title=RoleType.IG_LEAD_ROLE("INACT")),
            verified=True,
            created_by=self.admin,
        )

        UserIgLink.objects.create(
            id=str(uuid.uuid4()),
            user=self.student,
            ig=self.webdev_ig,
            assignment_type=UserIgLink.AssignmentType.LEARNER,
            is_active=True,
            created_by=self.student,
        )
        self.channel = Channel.objects.create(
            id=str(uuid.uuid4()),
            name="web-development",
            discord_id="123456",
            created_by=self.admin,
            updated_by=self.admin,
        )
        self.task_type = TaskType.objects.create(
            id=str(uuid.uuid4()),
            title="Challenge",
            created_by=self.admin,
            updated_by=self.admin,
        )
        self.level = Level.objects.create(
            id=str(uuid.uuid4()),
            level_order=4,
            name="Level 4",
            karma=400,
            created_by=self.admin,
            updated_by=self.admin,
        )
        self.skill_django = Skill.objects.create(
            id=str(uuid.uuid4()),
            name="Django",
            code="DJANGO",
            is_active=True,
            created_by=self.admin,
            updated_by=self.admin,
        )
        self.skill_drf = Skill.objects.create(
            id=str(uuid.uuid4()),
            name="DRF",
            code="DRF",
            is_active=True,
            created_by=self.admin,
            updated_by=self.admin,
        )

    def _auth(self, user, roles):
        self.client.credentials(HTTP_AUTHORIZATION=bearer(str(user.id), roles))

    def _anon(self):
        self.client.credentials()

    def test_role_boundaries_and_dropdown_access(self):
        # Anonymous rejected on protected endpoints; allowed on public feed
        self._anon()
        for url in [
            "/api/v1/dashboard/ig/?scope=lead",
            "/api/v1/dashboard/ig/tasks/",
            "/api/v1/dashboard/task/pending/",
            "/api/v1/dashboard/task/channel/",
        ]:
            self.assertIn(self.client.get(url).status_code, (401, 403), url)
        self.assertEqual(self.client.get("/api/v1/dashboard/task/list/").status_code, 200)

        # Student denied on IG Lead, dropdown, and approval routes
        self._auth(self.student, [RoleType.STUDENT.value])
        for url in [
            "/api/v1/dashboard/ig/?scope=lead",
            "/api/v1/dashboard/ig/tasks/",
            "/api/v1/dashboard/task/pending/",
            "/api/v1/dashboard/task/channel/",
            "/api/v1/dashboard/task/level/",
            "/api/v1/dashboard/task/task-types/",
            "/api/v1/dashboard/task/ig/",
            "/api/v1/dashboard/task/organization/",
        ]:
            self.assertEqual(self.client.get(url).status_code, 403, url)
        self.assertEqual(
            self.client.post("/api/v1/dashboard/ig/tasks/", {"title": "Hack"}, format="json").status_code,
            403,
        )

        # CampusIGLead, Mentor-only, global IG Lead (without {code} IGLead), unverified IG Lead
        for user, roles, expect_dropdown in [
            (self.campus_lead, [RoleType.IG_CAMPUS_LEAD_ROLE("WEBDEV")], 403),
            (self.mentor_only, [RoleType.MENTOR.value], 200),
            (self.global_ig_lead, [RoleType.IG_LEAD.value], 200),
            (self.unverified_lead, [RoleType.IG_LEAD_ROLE("WEBDEV")], 403),
        ]:
            self._auth(user, roles)
            self.assertEqual(self.client.get("/api/v1/dashboard/ig/?scope=lead").status_code, 403, user.id)
            self.assertEqual(self.client.get("/api/v1/dashboard/ig/tasks/").status_code, 403, user.id)
            self.assertEqual(self.client.post("/api/v1/dashboard/ig/tasks/", {}, format="json").status_code, 403)
            self.assertEqual(self.client.get("/api/v1/dashboard/task/pending/").status_code, 403, user.id)
            self.assertEqual(self.client.get("/api/v1/dashboard/task/channel/").status_code, expect_dropdown, user.id)

        # Verified IG Lead sees only active assigned IGs and can access all form dropdowns
        self._auth(self.webdev_lead, [RoleType.IG_LEAD_ROLE("WEBDEV")])
        self.assertEqual(self.client.get("/api/v1/dashboard/ig/?scope=invalid").status_code, 400)
        scope_resp = self.client.get("/api/v1/dashboard/ig/?scope=lead")
        self.assertEqual(scope_resp.status_code, 200)
        led_igs = scope_resp.json()["response"]["data"]
        self.assertEqual([g["code"] for g in led_igs], ["WEBDEV"])
        self.assertIn("created_by", led_igs[0])
        self.assertIn("updated_by", led_igs[0])

        for dd in [
            "/api/v1/dashboard/task/channel/",
            "/api/v1/dashboard/task/level/",
            "/api/v1/dashboard/task/task-types/",
            "/api/v1/dashboard/task/ig/",
            "/api/v1/dashboard/task/organization/",
        ]:
            self.assertEqual(self.client.get(dd).status_code, 200, dd)

    def test_locked_fields_validation_and_skill_snapshots(self):
        self._auth(self.webdev_lead, [RoleType.IG_LEAD_ROLE("WEBDEV")])
        base_payload = {
            "title": "Build API",
            "hashtag": "#webdev-api-lock",
            "karma": 100,
            "ig": str(self.webdev_ig.id),
            "type": str(self.task_type.id),
        }

        for locked_field, val in [
            ("usage_count", 5),
            ("variable_karma", True),
            ("bonus_karma", 50),
            ("bonus_time", "2027-01-01T00:00:00Z"),
            ("active", True),
            ("approval_status", "approved"),
        ]:
            resp = self.client.post(
                "/api/v1/dashboard/ig/tasks/",
                {**base_payload, "hashtag": f"#lock-{locked_field}", locked_field: val},
                format="json",
            )
            self.assertEqual(resp.status_code, 400, locked_field)
            self.assertIn(locked_field, resp.json()["message"])

        # Explicit skill_ids=null rejected; inactive IG rejected
        self.assertEqual(
            self.client.post(
                "/api/v1/dashboard/ig/tasks/",
                {**base_payload, "hashtag": "#null-skills", "skill_ids": None},
                format="json",
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/dashboard/ig/tasks/",
                {**base_payload, "hashtag": "#inactive-ig", "ig": str(self.inactive_ig.id)},
                format="json",
            ).status_code,
            400,
        )

        # Create task with skill_django, then update to skill_drf; verify snapshot tracks both
        c_resp = self.client.post(
            "/api/v1/dashboard/ig/tasks/",
            {**base_payload, "skill_ids": [str(self.skill_django.id)]},
            format="json",
        )
        self.assertEqual(c_resp.status_code, 200)
        task_id = c_resp.json()["response"]["id"]

        # Duplicate hashtag rejected
        self.assertEqual(
            self.client.post("/api/v1/dashboard/ig/tasks/", base_payload, format="json").status_code,
            400,
        )

        # Locked field on PATCH (even alone) rejected before write
        self.assertEqual(
            self.client.patch(
                f"/api/v1/dashboard/ig/tasks/{task_id}/",
                {"usage_count": 10},
                format="json",
            ).status_code,
            400,
        )

        p_resp = self.client.patch(
            f"/api/v1/dashboard/ig/tasks/{task_id}/",
            {"skill_ids": [str(self.skill_drf.id)]},
            format="json",
        )
        self.assertEqual(p_resp.status_code, 200)

        # Invalid calendar date rejected cleanly with 400
        self.assertEqual(
            self.client.get(
                f"/api/v1/dashboard/ig/tasks/{task_id}/history/?date_from=2026-02-30"
            ).status_code,
            400,
        )

        # Locked aliases (`event_id`, `id`), non-object body (`[]`), and signed INT karma overflow rejected cleanly
        self.assertEqual(
            self.client.patch(
                f"/api/v1/dashboard/ig/tasks/{task_id}/",
                {"event_id": str(uuid.uuid4())},
                format="json",
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post("/api/v1/dashboard/ig/tasks/", [1], format="json").status_code,
            400,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/v1/dashboard/ig/tasks/{task_id}/",
                {"karma": 2147483648},
                format="json",
            ).status_code,
            400,
        )

        h_resp = self.client.get(f"/api/v1/dashboard/ig/tasks/{task_id}/history/")
        self.assertEqual(h_resp.status_code, 200)
        entries = h_resp.json()["response"]["data"]
        update_entry = next(e for e in entries if e["action_type"] == SystemActionLog.ActionType.TASK_UPDATE.value)
        self.assertEqual(update_entry["old_data"]["skill_ids"], [str(self.skill_django.id)])
        self.assertEqual(update_entry["new_data"]["skill_ids"], [str(self.skill_drf.id)])

    def test_full_verification_feedback_resubmit_and_student_visibility(self):
        # Cross-IG create denied for CRD IGLead targeting WEBDEV IG
        self._auth(self.crd_lead, [RoleType.IG_LEAD_ROLE("CRD")])
        self.assertEqual(
            self.client.post(
                "/api/v1/dashboard/ig/tasks/",
                {
                    "title": "Cross IG",
                    "hashtag": "#cross-ig",
                    "karma": 50,
                    "ig": str(self.webdev_ig.id),
                    "type": str(self.task_type.id),
                },
                format="json",
            ).status_code,
            403,
        )

        self._auth(self.webdev_lead, [RoleType.IG_LEAD_ROLE("WEBDEV"), RoleType.MENTOR.value])
        c_resp = self.client.post(
            "/api/v1/dashboard/ig/tasks/",
            {
                "title": "Django REST Task",
                "hashtag": "#webdev-drf-flow",
                "description": "Build and test endpoints.",
                "karma": 200,
                "ig": str(self.webdev_ig.id),
                "type": str(self.task_type.id),
                "level": str(self.level.id),
                "channel": str(self.channel.id),
            },
            format="json",
        )
        self.assertEqual(c_resp.status_code, 200)
        task_id = c_resp.json()["response"]["id"]

        # Unrelated IG Lead cannot read/edit/delete
        self._auth(self.crd_lead, [RoleType.IG_LEAD_ROLE("CRD")])
        self.assertEqual(self.client.get(f"/api/v1/dashboard/ig/tasks/{task_id}/").status_code, 403)
        self.assertEqual(self.client.get(f"/api/v1/dashboard/ig/tasks/{task_id}/history/").status_code, 403)

        # Student does NOT see pending task
        self._auth(self.student, [RoleType.STUDENT.value])
        pub_ids = [t["id"] for t in self.client.get("/api/v1/dashboard/task/list/").json()["response"]["become_expert"]]
        self.assertNotIn(task_id, pub_ids)

        # Unrelated Cluster Lead (creative) cannot see or review coder task
        self._auth(self.creative_cl, [RoleType.IG_CLUSTER_LEAD_ROLE("creative")])
        self.assertEqual(len(self.client.get("/api/v1/dashboard/task/pending/").json()["response"]["tasks"]), 0)
        self.assertEqual(
            self.client.patch(f"/api/v1/dashboard/task/{task_id}/review/", {"action": "approve"}, format="json").status_code,
            403,
        )

        # Matching Cluster Lead sees task under source=ig_lead (and NOT source=mentor)
        self._auth(self.coder_cl, [RoleType.IG_CLUSTER_LEAD_ROLE("coder")])
        q_resp = self.client.get("/api/v1/dashboard/task/pending/?source=ig_lead&cluster=coder")
        self.assertEqual(q_resp.status_code, 200)
        self.assertEqual([t["id"] for t in q_resp.json()["response"]["tasks"]], [task_id])
        self.assertEqual(
            len(self.client.get("/api/v1/dashboard/task/pending/?source=mentor").json()["response"]["tasks"]),
            0,
        )

        # Cluster Lead cannot pass Admin-only config overrides
        self.assertEqual(
            self.client.patch(
                f"/api/v1/dashboard/task/{task_id}/review/",
                {"action": "approve", "usage_count": 2},
                format="json",
            ).status_code,
            403,
        )

        # Validation guards on review: non-string reason, stale expected_updated_at
        self.assertEqual(
            self.client.patch(
                f"/api/v1/dashboard/task/{task_id}/review/",
                {"action": "reject", "reason": 123},
                format="json",
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/v1/dashboard/task/{task_id}/review/",
                {"action": "approve", "expected_updated_at": "1999-01-01T00:00:00Z"},
                format="json",
            ).status_code,
            409,
        )

        # Reject -> notification created -> IG Lead PATCH resubmits
        rej = self.client.patch(
            f"/api/v1/dashboard/task/{task_id}/review/",
            {"action": "reject", "reason": "Lower karma to 100."},
            format="json",
        )
        self.assertEqual(rej.status_code, 200)
        self.assertTrue(Notification.objects.filter(user=self.webdev_lead, title="Task Rejected").exists())

        self._auth(self.webdev_lead, [RoleType.IG_LEAD_ROLE("WEBDEV")])
        resub = self.client.patch(
            f"/api/v1/dashboard/ig/tasks/{task_id}/",
            {"karma": 100},
            format="json",
        )
        self.assertEqual(resub.status_code, 200)
        self.assertEqual(resub.json()["response"]["approval_status"], "pending")

        # Cluster Lead request_changes -> IG Lead PUT resubmit
        self._auth(self.coder_cl, [RoleType.IG_CLUSTER_LEAD_ROLE("coder")])
        rc = self.client.patch(
            f"/api/v1/dashboard/task/{task_id}/review/",
            {"action": "request_changes", "reason": "Add verification instructions."},
            format="json",
        )
        self.assertEqual(rc.status_code, 200)

        self._auth(self.webdev_lead, [RoleType.IG_LEAD_ROLE("WEBDEV")])
        put_resp = self.client.put(
            f"/api/v1/dashboard/ig/tasks/{task_id}/",
            {
                "title": "Django REST Task v2",
                "hashtag": "#webdev-drf-flow",
                "description": "Updated instructions.",
                "karma": 100,
                "ig": str(self.webdev_ig.id),
                "type": str(self.task_type.id),
            },
            format="json",
        )
        self.assertEqual(put_resp.status_code, 200)
        put_updated_at = put_resp.json()["response"]["updated_at"].replace("+00:00", "Z")

        # Admin invalid override checks ("++5", float, bool, overflow, bad date) + approve with matching Z timestamp
        self._auth(self.admin, [RoleType.ADMIN.value])
        for bad_payload in [
            {"action": "approve", "usage_count": "++5"},
            {"action": "approve", "usage_count": 1.5},
            {"action": "approve", "usage_count": True},
            {"action": "approve", "usage_count": 2147483648},
            {"action": "approve", "bonus_time": "2026-02-30T12:00:00Z"},
        ]:
            self.assertEqual(
                self.client.patch(f"/api/v1/dashboard/task/{task_id}/review/", bad_payload, format="json").status_code,
                400,
            )

        app_resp = self.client.patch(
            f"/api/v1/dashboard/task/{task_id}/review/",
            {
                "action": "approve",
                "reason": 999,  # ignored on approve
                "expected_updated_at": put_updated_at,
                "usage_count": 2,
                "variable_karma": True,
                "bonus_karma": 25,
            },
            format="json",
        )
        self.assertEqual(app_resp.status_code, 200)
        self.assertTrue(app_resp.json()["response"]["active"])

        # Student NOW sees approved task under become_expert
        self._auth(self.student, [RoleType.STUDENT.value])
        pub_ids = [t["id"] for t in self.client.get("/api/v1/dashboard/task/list/").json()["response"]["become_expert"]]
        self.assertIn(task_id, pub_ids)

        # IG Lead cannot delete, PATCH, or PUT an already-approved task
        self._auth(self.webdev_lead, [RoleType.IG_LEAD_ROLE("WEBDEV")])
        self.assertEqual(self.client.delete(f"/api/v1/dashboard/ig/tasks/{task_id}/").status_code, 400)
        for bad_edit in (
            self.client.patch(f"/api/v1/dashboard/ig/tasks/{task_id}/", {"title": "Post-Approval Edit"}, format="json"),
            self.client.put(
                f"/api/v1/dashboard/ig/tasks/{task_id}/",
                {
                    "title": "Post-Approval Edit",
                    "hashtag": "#webdev-drf-flow",
                    "description": "Updated",
                    "karma": 100,
                    "ig": str(self.webdev_ig.id),
                    "type": str(self.task_type.id),
                },
                format="json",
            ),
        ):
            self.assertEqual(bad_edit.status_code, 400)
            self.assertEqual(
                bad_edit.json()["message"]["general"],
                ["Cannot edit an approved task."],
            )
        app_notif = Notification.objects.filter(user=self.webdev_lead, title="Task Approved").latest("created_at")
        self.assertEqual(app_notif.url, f"/dashboard/ig/tasks/{task_id}/")

    def test_self_review_guard_provenance_and_soft_delete_visibility(self):
        # Give webdev_lead coder ClusterIGLead as well; verify naming matches IGLead convention
        self.assertEqual(RoleType.IG_CLUSTER_LEAD_ROLE("coder"), "coder ClusterIGLead")
        cl_role = Role.objects.get(title=RoleType.IG_CLUSTER_LEAD_ROLE("coder"))
        UserRoleLink.objects.create(user=self.webdev_lead, role=cl_role, verified=True, created_by=self.admin)

        self._auth(self.webdev_lead, [RoleType.IG_LEAD_ROLE("WEBDEV"), RoleType.IG_CLUSTER_LEAD_ROLE("coder")])
        c_resp = self.client.post(
            "/api/v1/dashboard/ig/tasks/",
            {
                "title": "Self Review Guard Task",
                "hashtag": "#webdev-self-guard",
                "karma": 50,
                "ig": str(self.webdev_ig.id),
                "type": str(self.task_type.id),
            },
            format="json",
        )
        task_id = c_resp.json()["response"]["id"]

        # Original creator cannot self-approve
        self.assertEqual(
            self.client.patch(f"/api/v1/dashboard/task/{task_id}/review/", {"action": "approve"}, format="json").status_code,
            403,
        )

        # Co-lead edits task (changes requested_by to webdev_colead, created_by remains webdev_lead)
        self._auth(self.webdev_colead, [RoleType.IG_LEAD_ROLE("WEBDEV")])
        self.assertEqual(
            self.client.patch(f"/api/v1/dashboard/ig/tasks/{task_id}/", {"karma": 60}, format="json").status_code,
            200,
        )

        # Original author STILL blocked from approving their task after co-lead edit
        self._auth(self.webdev_lead, [RoleType.IG_LEAD_ROLE("WEBDEV"), RoleType.IG_CLUSTER_LEAD_ROLE("coder")])
        self.assertEqual(
            self.client.patch(f"/api/v1/dashboard/task/{task_id}/review/", {"action": "approve"}, format="json").status_code,
            403,
        )

        # IG Lead cannot hijack a platform/Admin or company task linked to their IG
        platform_task = TaskList.objects.create(
            id=str(uuid.uuid4()),
            hashtag="#platform-webdev",
            title="Platform Task",
            karma=100,
            ig=self.webdev_ig,
            type=self.task_type,
            active=True,
            approval_status="approved",
            created_by=self.admin,
            updated_by=self.admin,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/v1/dashboard/ig/tasks/{platform_task.id}/",
                {"title": "Hijacked"},
                format="json",
            ).status_code,
            403,
        )

        # Soft-delete IG task & event-linked task; confirm hidden from readers while history remains
        now = DateTimeUtils.get_current_utc_time()
        event = Event.objects.create(
            id=str(uuid.uuid4()),
            title="Test Event",
            description="Event desc",
            scope=Event.Scope.GLOBAL,
            status=Event.Status.PUBLISHED,
            start_datetime=now,
            end_datetime=now + timedelta(days=2),
            created_by=self.admin,
            updated_by=self.admin,
        )
        event_task = TaskList.objects.create(
            id=str(uuid.uuid4()),
            hashtag="#event-soft-del",
            title="Event Task",
            karma=50,
            ig=self.webdev_ig,
            type=self.task_type,
            event_fk=event,
            active=True,
            approval_status="approved",
            requested_by=self.webdev_lead,
            created_by=self.webdev_lead,
            updated_by=self.admin,
        )

        self._auth(self.admin, [RoleType.ADMIN.value])
        self.assertEqual(self.client.delete(f"/api/v1/dashboard/task/{event_task.id}/").status_code, 200)
        self.assertEqual(EventDetailSerializer().get_linked_tasks(event), [])
        self.assertEqual(
            len(self.client.get(f"/api/v1/dashboard/events/manage/{event.id}/tasks/").json()["response"]["data"]),
            0,
        )

        # IG Lead soft-deletes pending IG task -> 404 detail, history still shows TASK_DELETE
        self._auth(self.webdev_lead, [RoleType.IG_LEAD_ROLE("WEBDEV")])
        self.assertEqual(self.client.delete(f"/api/v1/dashboard/ig/tasks/{task_id}/").status_code, 200)
        self.assertEqual(self.client.get(f"/api/v1/dashboard/ig/tasks/{task_id}/").status_code, 404)
        del_hist = self.client.get(f"/api/v1/dashboard/ig/tasks/{task_id}/history/?action_type=TASK_DELETE")
        self.assertEqual(del_hist.status_code, 200)
        self.assertEqual(len(del_hist.json()["response"]["data"]), 1)

        # Reusing a soft-deleted task's hashtag returns a specific deleted-task error
        dup_deleted = self.client.post(
            "/api/v1/dashboard/ig/tasks/",
            {
                "title": "Reuse Deleted Hashtag",
                "hashtag": "#webdev-self-guard",
                "karma": 50,
                "ig": str(self.webdev_ig.id),
                "type": str(self.task_type.id),
            },
            format="json",
        )
        self.assertEqual(dup_deleted.status_code, 400)
        self.assertIn(
            "This hashtag was used by a deleted task.",
            dup_deleted.json()["message"]["hashtag"],
        )

    def test_cluster_lead_isolated_from_company_mentor_and_event_tasks(self):
        company_user = make_user("company-user", {RoleType.COMPANY.value: True})
        company = Company.objects.create(
            id=str(uuid.uuid4()),
            company_user=company_user,
            name="Acme Corp",
            description="Test company",
            slug="acme-corp",
            status="active",
        )
        now = DateTimeUtils.get_current_utc_time()
        event = Event.objects.create(
            id=str(uuid.uuid4()),
            title="Coder Hackathon",
            description="Hackathon",
            scope=Event.Scope.GLOBAL,
            status=Event.Status.PUBLISHED,
            start_datetime=now,
            end_datetime=now + timedelta(days=1),
            created_by=self.admin,
            updated_by=self.admin,
        )

        # Pending Company task tagged to coder IG (WEBDEV)
        company_task = TaskList.objects.create(
            id=str(uuid.uuid4()),
            hashtag="#company-webdev",
            title="Company Webdev Task",
            karma=100,
            ig=self.webdev_ig,
            type=self.task_type,
            active=False,
            approval_status="pending",
            submitted_by_company=company,
            requested_by=company_user,
            created_by=company_user,
            updated_by=company_user,
        )
        # Pending Mentor task tagged to WEBDEV (submitted by mentor_only AND by dual-role webdev_lead)
        mentor_task = TaskList.objects.create(
            id=str(uuid.uuid4()),
            hashtag="#mentor-webdev",
            title="Mentor Webdev Task",
            karma=100,
            ig=self.webdev_ig,
            type=self.task_type,
            active=False,
            approval_status="pending",
            requested_by=self.mentor_only,
            created_by=self.mentor_only,
            updated_by=self.mentor_only,
        )
        dual_mentor_task = TaskList.objects.create(
            id=str(uuid.uuid4()),
            hashtag="#dual-mentor-webdev",
            title="Dual Role Mentor Task",
            karma=100,
            ig=self.webdev_ig,
            type=self.task_type,
            active=False,
            approval_status="pending",
            requested_by=self.webdev_lead,
            created_by=self.webdev_lead,
            updated_by=self.webdev_lead,
        )
        # Pending Event task tagged to WEBDEV
        event_task = TaskList.objects.create(
            id=str(uuid.uuid4()),
            hashtag="#event-webdev",
            title="Event Webdev Task",
            karma=100,
            ig=self.webdev_ig,
            type=self.task_type,
            event_fk=event,
            active=False,
            approval_status="pending",
            requested_by=self.webdev_colead,
            created_by=self.webdev_colead,
            updated_by=self.webdev_colead,
        )
        # Role-only task created directly in DB without SystemActionLog submission_source="ig_lead"
        # must NOT be inferred as an IG Lead submission solely from requested_by roles
        role_only_task = TaskList.objects.create(
            id=str(uuid.uuid4()),
            hashtag="#role-only-webdev",
            title="Role Only Legacy Row",
            karma=100,
            ig=self.webdev_ig,
            type=self.task_type,
            active=False,
            approval_status="pending",
            requested_by=self.webdev_colead,
            created_by=self.webdev_colead,
            updated_by=self.webdev_colead,
        )
        # Genuine IG Lead task tagged to WEBDEV (via POST /ig/tasks/)
        self._auth(self.webdev_colead, [RoleType.IG_LEAD_ROLE("WEBDEV")])
        ig_resp = self.client.post(
            "/api/v1/dashboard/ig/tasks/",
            {
                "title": "Legit IG Lead Task",
                "hashtag": "#legit-ig-task",
                "karma": 100,
                "ig": str(self.webdev_ig.id),
                "type": str(self.task_type.id),
            },
            format="json",
        )
        self.assertEqual(ig_resp.status_code, 200)
        legit_ig_task_id = ig_resp.json()["response"]["id"]

        # coder ClusterIGLead MUST only see the legitimate IG Lead task, and CANNOT review or view history for company/mentor/event tasks
        self._auth(self.coder_cl, [RoleType.IG_CLUSTER_LEAD_ROLE("coder")])
        queue = self.client.get("/api/v1/dashboard/task/pending/").json()["response"]["tasks"]
        self.assertEqual([t["id"] for t in queue], [legit_ig_task_id])

        # Even explicit source=company or source=mentor leaks nothing to Cluster Lead
        for src in ("company", "mentor", "admin"):
            q_src = self.client.get(f"/api/v1/dashboard/task/pending/?source={src}").json()["response"]["tasks"]
            self.assertEqual(q_src, [], src)

        for non_ig_task in (company_task, mentor_task, dual_mentor_task, event_task, role_only_task):
            self.assertEqual(
                self.client.patch(
                    f"/api/v1/dashboard/task/{non_ig_task.id}/review/",
                    {"action": "approve"},
                    format="json",
                ).status_code,
                403,
                non_ig_task.hashtag,
            )
            self.assertEqual(
                self.client.get(f"/api/v1/dashboard/ig/tasks/{non_ig_task.id}/history/").status_code,
                403,
                non_ig_task.hashtag,
            )

        # IG Lead task list & detail also exclude company/mentor/event tasks even when linked to WEBDEV
        self._auth(self.webdev_colead, [RoleType.IG_LEAD_ROLE("WEBDEV")])
        ig_list = self.client.get("/api/v1/dashboard/ig/tasks/").json()["response"]["data"]
        self.assertEqual([t["id"] for t in ig_list], [legit_ig_task_id])
        for non_ig_task in (company_task, mentor_task, dual_mentor_task, event_task, role_only_task):
            self.assertEqual(
                self.client.get(f"/api/v1/dashboard/ig/tasks/{non_ig_task.id}/").status_code,
                403,
                non_ig_task.hashtag,
            )

        # Admin CAN still see and approve Company, Mentor, Event, and IG Lead tasks
        self._auth(self.admin, [RoleType.ADMIN.value])
        admin_queue_ids = {
            t["id"] for t in self.client.get("/api/v1/dashboard/task/pending/").json()["response"]["tasks"]
        }
        self.assertTrue(
            {company_task.id, mentor_task.id, dual_mentor_task.id, event_task.id, legit_ig_task_id}.issubset(
                admin_queue_ids
            )
        )
        self.assertEqual(
            self.client.patch(
                f"/api/v1/dashboard/task/{company_task.id}/review/",
                {"action": "approve"},
                format="json",
            ).status_code,
            200,
        )
        # Company task approval notification must NOT attach IG Lead frontend route URL
        comp_notif = Notification.objects.filter(user=company_user, title="Task Approved").latest("created_at")
        self.assertIsNone(comp_notif.url)

        # Deleting a mentor task notifies without IG Lead route URL; deleting an IG task keeps IG URL;
        # missing task on TaskAPI retains 404 (matching GET/PUT/upstream dev); missing task on review retains 400
        self.assertEqual(
            self.client.delete(f"/api/v1/dashboard/task/{mentor_task.id}/").status_code,
            200,
        )
        self.assertEqual(
            self.client.delete(f"/api/v1/dashboard/task/{mentor_task.id}/").status_code,
            404,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/v1/dashboard/task/{mentor_task.id}/review/",
                {"action": "approve"},
                format="json",
            ).status_code,
            400,
        )
        mentor_notif = Notification.objects.filter(user=self.mentor_only, title="Task Deleted").latest("created_at")
        self.assertIsNone(mentor_notif.url)

        self.assertEqual(
            self.client.delete(f"/api/v1/dashboard/task/{legit_ig_task_id}/").status_code,
            200,
        )
        ig_del_notif = Notification.objects.filter(user=self.webdev_colead, title="Task Deleted").latest("created_at")
        self.assertEqual(ig_del_notif.url, "/dashboard/ig/tasks/")

        # Non-reviewer calling review endpoint on nonexistent task gets 403 (not 400 missing-task leak)
        self._auth(self.student, [RoleType.STUDENT.value])
        self.assertEqual(
            self.client.patch(
                f"/api/v1/dashboard/task/{uuid.uuid4()}/review/",
                {"action": "approve"},
                format="json",
            ).status_code,
            403,
        )

        # Fellow/Admin cannot activate an unapproved pending IG Lead task via staff PUT
        self._auth(self.webdev_colead, [RoleType.IG_LEAD_ROLE("WEBDEV")])
        ig_pending_id = self.client.post(
            "/api/v1/dashboard/ig/tasks/",
            {
                "title": "Bypass Guard Task",
                "hashtag": "#bypass-guard-ig",
                "karma": 50,
                "ig": str(self.webdev_ig.id),
                "type": str(self.task_type.id),
            },
            format="json",
        ).json()["response"]["id"]

        self._auth(self.admin, [RoleType.ADMIN.value])
        self.assertEqual(
            self.client.put(
                f"/api/v1/dashboard/task/{ig_pending_id}/",
                {"active": True},
                format="json",
            ).status_code,
            400,
        )
        # Surviving IG task remains discoverable even if requested_by becomes NULL
        TaskList.objects.filter(id=ig_pending_id).update(requested_by=None)
        self._auth(self.coder_cl, [RoleType.IG_CLUSTER_LEAD_ROLE("coder")])
        cl_ids = [t["id"] for t in self.client.get("/api/v1/dashboard/task/pending/").json()["response"]["tasks"]]
        self.assertIn(ig_pending_id, cl_ids)

        # notify_cluster_leads_for_task excludes created_by so Admin fallback still runs if sole Cluster Lead was creator
        self.coder_cl.user_role_link_user.all().delete()
        from db.task import TaskList as TL
        from utils.task_verification import notify_cluster_leads_for_task
        sole_cl_role = Role.objects.get(title=RoleType.IG_CLUSTER_LEAD_ROLE("coder"))
        UserRoleLink.objects.get_or_create(
            user=self.webdev_lead, role=sole_cl_role, defaults={"verified": True, "created_by": self.admin}
        )
        Notification.objects.filter(title="IG Task Resubmitted").delete()
        self._auth(self.webdev_lead, [RoleType.IG_LEAD_ROLE("WEBDEV")])
        sole_id = self.client.post(
            "/api/v1/dashboard/ig/tasks/",
            {
                "title": "Fallback Notify Task",
                "hashtag": "#fallback-notify-ig",
                "karma": 50,
                "ig": str(self.webdev_ig.id),
                "type": str(self.task_type.id),
            },
            format="json",
        ).json()["response"]["id"]
        notify_cluster_leads_for_task(TL.objects.get(id=sole_id), self.webdev_colead, is_resubmission=True)
        self.assertFalse(Notification.objects.filter(user=self.webdev_lead, title="IG Task Resubmitted").exists())
        self.assertTrue(Notification.objects.filter(user=self.admin, title="IG Task Resubmitted").exists())
