"""Campus score: points, permissions, claims, and the existing delete, merge and
college change paths that touch it.

Real tables in in-memory SQLite. Run with the SQLite environment only:

    DATABASE_ENGINE=django.db.backends.sqlite3 DATABASE_NAME=":memory:" \\
    DATABASE_USER= DATABASE_PASSWORD= DATABASE_HOST= DATABASE_PORT= \\
    python -m pytest api/dashboard/campus/campus_score/tests \\
        -p no:cacheprovider --import-mode=importlib
"""
import datetime
from unittest import mock

from django.apps import apps
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

import mulearnbackend.urls  # noqa: F401  loads every model, so MODELS below is complete
from api.dashboard.campus.campus_score import cache as board_cache
from api.dashboard.campus.campus_score.errors import SubmissionError
from api.dashboard.campus.campus_score.submission import services
from api.dashboard.campus.campus_score.submission.serializers import (
    SubmissionCreateSerializer,
    SubmissionUpdateSerializer,
)
from db.campus_submission import (
    CampusCvpTask,
    CampusMonthlyKarma,
    CampusPointsLedger,
    CampusProgram,
    CampusSubmission,
    CampusSubmissionIgLink,
)
from db.events import Event
from db.impact_project import ImpactProject
from db.learning_circle import CircleMeetingLog, LearningCircle
from db.mentor import SystemActionLog
from db.organization import Country, District, Organization, State, UnverifiedOrganization, UserOrganizationLink, Zone
from db.task import InterestGroup
from db.user import Role, UserRoleLink
from utils.tests.unmanaged_db import UnmanagedDbTestCase, bearer, make_user
from utils.types import OrganizationType, RoleType

API = "/api/v1/dashboard"
SCORE = f"{API}/campus/campus-score"
ADMIN, CAT, LEAD = RoleType.ADMIN.value, RoleType.CAMPUS_ACTIVATION_TEAM.value, RoleType.CAMPUS_LEAD.value
Status = CampusSubmission.Status


class CampusScoreTestCase(UnmanagedDbTestCase):
    # Deletes cascade widely, so create every table.
    MODELS = list(apps.get_app_config("db").get_models())

    def setUp(self):
        super().setUp()
        self.admin = make_user("admin", {ADMIN: True})
        self.cat = make_user("cat", {CAT: True})
        self.lead = make_user("lead", {LEAD: True})
        self.student_role = Role.objects.create(
            id="role-student", title=RoleType.STUDENT.value, created_by=self.admin, updated_by=self.admin,
        )
        self.a, self.b = self.college("A"), self.college("B")
        self.join(self.lead, self.a)
        self.ig = InterestGroup.objects.create(
            id="ig", name="IG", code="IG", created_by=self.admin, updated_by=self.admin,
        )
        for target in ("api.dashboard.ig.dash_ig_view", "api.dashboard.organisation.organisation_views",
                       "api.dashboard.profile.profile_view"):
            patcher = mock.patch(f"{target}.DiscordWebhooks")
            patcher.start()
            self.addCleanup(patcher.stop)

    def college(self, code, org_type=OrganizationType.COLLEGE.value, **extra):
        return Organization.objects.create(
            id=f"org-{code}", code=code, title=code, org_type=org_type,
            created_by=self.admin, updated_by=self.admin, **extra,
        )

    def join(self, user, org):
        return UserOrganizationLink.objects.create(user=user, org=org, verified=True, created_by=user)

    def client_for(self, user):
        client = APIClient(raise_request_exception=False)
        client.credentials(HTTP_AUTHORIZATION=bearer(user.id, []))
        return client

    def call(self, user, method, path, data=None):
        return getattr(self.client_for(user), method)(path, data=data, format="json")

    def submission(self, org=None, kind="MUMENT", status=Status.SUBMITTED, **extra):
        return CampusSubmission.objects.create(
            org=org or self.a, submission_type=kind, status=status, title="Work",
            created_by=self.lead, updated_by=self.lead, **extra,
        )

    def cvp_task(self):
        today = datetime.date.today()
        return CampusCvpTask.objects.create(
            title="T", description="d", deliverables="d", status="ACTIVE",
            start_date=today, end_date=today, created_by=self.admin, updated_by=self.admin,
        )

    def event(self, org):
        now = timezone.now()
        return Event.objects.create(
            id="event", title="E", slug="e", start_datetime=now, end_datetime=now, organiser_org=org,
            scope_org=org, created_by=self.admin, updated_by=self.admin,
        )

    def claimed_meeting(self, org, creator=None):
        """An LC submission that claims a meeting of a circle of `org`."""
        circle = LearningCircle.objects.create(
            id="circle", ig=self.ig, org=org, title="C", created_by=self.admin,
        )
        meeting = CircleMeetingLog.objects.create(
            id="meeting", circle_id=circle, title="M", description="d", mode="online", coord_x=0, coord_y=0,
            meet_place="p", meet_time=timezone.now(), duration=1, created_by=creator or self.admin,
        )
        program = CampusProgram.objects.create(
            program_type="LC_SESSION", circle_meeting=meeting, created_by=self.lead, updated_by=self.lead,
        )
        return self.submission(org, "LC", campus_program=program)

    def holds_lead(self, user=None):
        return UserRoleLink.objects.filter(user=user or self.lead, role__title=LEAD).exists()


class ReviewTests(CampusScoreTestCase):
    def review(self, user, sub, action, note="n"):
        return self.call(user, "post", f"{SCORE}/review/{sub.id}/{action}/", {"note": note})

    def points(self, sub):
        return list(CampusPointsLedger.objects.filter(submission=sub).order_by("-points").values_list("points", flat=True))

    def test_approve_awards_once_and_revoke_reverses(self):
        sub = self.submission()
        self.assertEqual(self.review(self.cat, sub, "approve").status_code, 200)
        self.assertEqual(self.review(self.cat, sub, "approve").status_code, 409)
        self.assertEqual(self.points(sub), [100])
        self.assertEqual(self.review(self.cat, sub, "revoke").status_code, 403)
        self.assertEqual(self.review(self.admin, sub, "revoke").status_code, 200)
        self.assertEqual(self.points(sub), [100, -100])

    def test_reviewer_cannot_review_own_campus(self):
        self.join(self.cat, self.a)
        sub = self.submission()
        self.assertEqual(self.review(self.cat, sub, "approve").status_code, 403)
        self.assertEqual(self.points(sub), [])

    def test_lead_cannot_review_or_open_another_campus(self):
        other = self.submission(self.b, status=Status.DRAFT)
        self.assertEqual(self.review(self.lead, other, "approve").status_code, 403)
        path = f"{SCORE}/submissions/{other.id}/"
        for method in ("get", "patch", "delete"):
            self.assertEqual(self.call(self.lead, method, path).status_code, 404, method)

    def test_date_filters_use_ist_days(self):
        sub = self.submission()
        log = SystemActionLog.objects.create(
            action_type="CAMPUS_SUB_SUBMIT", actor_user=self.lead, entity_name="campus_submission", entity_id=sub.id,
        )
        for hour, expected_day in ((20, "2027-01-05"), (18, "2027-01-04")):  # 01:30 IST next day; 23:30 IST
            SystemActionLog.objects.filter(pk=log.pk).update(
                created_at=datetime.datetime(2027, 1, 4, hour, 0, tzinfo=datetime.timezone.utc))
            for path, user in ((f"{SCORE}/review/", self.cat), (f"{SCORE}/logs/", self.admin)):
                for day in ("2027-01-04", "2027-01-05"):
                    response = self.call(user, "get", f"{path}?date_from={day}&date_to={day}")
                    self.assertEqual(response.status_code, 200)
                    count = response.json()["response"]["pagination"]["count"]
                    self.assertEqual(count, int(day == expected_day), (path, hour, day))

    def test_bad_dates_are_refused(self):
        for value in ("nope", "9999-12-31", "0001-01-01"):
            for key in ("date_from", "date_to"):
                if (key, value) in (("date_from", "9999-12-31"), ("date_to", "0001-01-01")):
                    continue  # still representable
                response = self.call(self.admin, "get", f"{SCORE}/logs/?{key}={value}")
                self.assertEqual(response.status_code, 400, (key, value))


class ClaimTests(CampusScoreTestCase):
    def created(self, details, kind="CVP"):
        serializer = SubmissionCreateSerializer(
            data={"submission_type": kind, "title": "t", "details": details}, context={"org_id": self.a.id},
        )
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    def edited(self, sub, details):
        serializer = SubmissionUpdateSerializer(
            data={"details": details}, context={"submission": CampusSubmission.objects.get(pk=sub.pk)},
        )
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    def refused(self, call, *args):
        with self.assertRaises(SubmissionError) as caught:
            call(*args)
        self.assertEqual(caught.exception.status_code, 409)

    def test_two_creates_at_once_claim_a_cvp_task_once(self):
        details = {"cvp_task_id": self.cvp_task().id}
        first, second = self.created(details), self.created(details)
        services.create_submission(self.a, self.lead, first)
        self.refused(services.create_submission, self.a, self.lead, second)
        self.assertEqual(CampusSubmission.objects.count(), 1)

    def test_two_edits_at_once_claim_a_cvp_task_once(self):
        details = {"cvp_task_id": self.cvp_task().id}
        one, two = (services.create_submission(self.a, self.lead, self.created({})) for _ in range(2))
        first, second = self.edited(one, details), self.edited(two, details)
        services.update_submission(one, self.lead, first)
        self.refused(services.update_submission, two, self.lead, second)
        services.update_submission(one, self.lead, first)  # keeping its own task is fine

    def test_two_edits_at_once_keep_the_lc_source_valid(self):
        event = self.event(self.a)
        sub = services.create_submission(self.a, self.lead, self.created({"program_type": "WORKSHOP"}, "LC"))
        to_session, to_event = self.edited(sub, {"program_type": "LC_SESSION"}), self.edited(sub, {"event_id": "event"})
        services.update_submission(sub, self.lead, to_session)
        self.refused(services.update_submission, sub, self.lead, to_event)
        program = CampusProgram.objects.get()
        self.assertEqual((program.program_type, program.event_id), ("LC_SESSION", None))
        both = self.edited(sub, {"program_type": "WORKSHOP", "event_id": event.id})
        services.update_submission(sub, self.lead, both)
        self.assertEqual(CampusProgram.objects.get().event_id, event.id)

    def test_failed_version_read_does_not_serve_a_dropped_board(self):
        cache.set(board_cache.leaderboard_key(), "old board")
        board_cache.clear_overall_leaderboard_cache()
        with mock.patch.object(board_cache.cache, "get", side_effect=ConnectionError):
            key = board_cache.leaderboard_key()
        self.assertIsNone(cache.get(key))


class CollegeChangeTests(CampusScoreTestCase):
    def setUp(self):
        super().setUp()
        self.draft = self.submission(self.b, status=Status.DRAFT)

    def assert_no_access_to_b(self):
        self.assertFalse(self.holds_lead())
        self.assertEqual(self.call(self.lead, "get", f"{SCORE}/submissions/{self.draft.id}/").status_code, 403)

    def test_change_college(self):
        path = f"{API}/college/change-college/"
        self.assertEqual(self.call(self.lead, "patch", path, {"org_id": self.a.id}).status_code, 200)
        self.assertTrue(self.holds_lead(), "same college keeps the role")
        self.assertEqual(self.call(self.lead, "patch", path, {"org_id": self.b.id}).status_code, 200)
        self.assert_no_access_to_b()

    def test_add_organization(self):
        path = f"{API}/user/organization/"
        community = self.college("COM", OrganizationType.COMMUNITY.value)
        for org in (self.a, community):
            self.assertEqual(self.call(self.lead, "post", path, {"organization": org.id}).status_code, 200)
            self.assertTrue(self.holds_lead(), org.code)
        self.assertEqual(self.call(self.lead, "post", path, {"organization": self.b.id}).status_code, 200)
        self.assert_no_access_to_b()

    def test_profile_communities(self):
        community = self.college("COM", OrganizationType.COMMUNITY.value)
        self.call(self.lead, "patch", f"{API}/profile/", {"communities": [community.id]})
        self.assertTrue(self.holds_lead())
        self.call(self.lead, "patch", f"{API}/profile/", {"communities": [self.b.id]})
        self.assert_no_access_to_b()

    def test_verified_organization_request(self):
        from api.dashboard.organisation.serializers import OrganizationVerifySerializer

        request = UnverifiedOrganization.objects.create(
            title="B", org_type=OrganizationType.COLLEGE.value, created_by=self.lead)
        serializer = OrganizationVerifySerializer(
            request, data={"verified": True, "org_id": self.b.id}, context={"user_id": self.admin.id})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        self.assert_no_access_to_b()

    def test_lead_without_a_college_link(self):
        UserOrganizationLink.objects.filter(user=self.lead).delete()
        self.call(self.lead, "patch", f"{API}/college/change-college/", {"org_id": self.b.id})
        self.assert_no_access_to_b()


class MergeAndDeleteTests(CampusScoreTestCase):
    def fill_old_college(self):
        """College B with claimed work, points and karma; A shares one month."""
        self.member = make_user("member")
        self.join(self.member, self.b)
        self.sub = self.claimed_meeting(self.b)
        event = self.event(self.b)
        workshop = CampusProgram.objects.create(
            program_type="WORKSHOP", event=event, created_by=self.lead, updated_by=self.lead)
        self.submission(self.b, "LC", campus_program=workshop)
        CampusPointsLedger.objects.create(
            org=self.b, submission=self.sub, submission_type="LC", entry_type="AWARD", points=50,
            formula_version="v", created_by=self.admin)
        for org, month, karma in ((self.a, 12, 10), (self.b, 12, 5), (self.b, 11, 7)):
            CampusMonthlyKarma.objects.create(org=org, year=2026, month=month, student_karma=karma)
        ImpactProject.objects.create(
            id="project", ig=self.ig, org=self.b, title="P", description="d",
            created_by=self.admin, updated_by=self.admin)

    def assert_moved_to_a(self):
        self.assertFalse(Organization.objects.filter(pk=self.b.pk).exists())
        self.assertEqual(UserOrganizationLink.objects.get(user=self.member).org_id, self.a.id)
        self.assertEqual(CampusSubmission.objects.filter(org=self.a).count(), 2)
        for model in (CampusPointsLedger, ImpactProject, LearningCircle):
            self.assertEqual(model.objects.get().org_id, self.a.id, model.__name__)
        event = Event.objects.get()
        self.assertEqual((event.organiser_org_id, event.scope_org_id), (self.a.id, self.a.id))
        karma = CampusMonthlyKarma.objects.order_by("month").values_list("org_id", "month", "student_karma")
        self.assertEqual(list(karma), [(self.a.id, 11, 7), (self.a.id, 12, 15)])

    def test_merge_colleges(self):
        self.fill_old_college()
        response = self.call(
            self.admin, "patch", f"{API}/organisation/merge_organizations/{self.a.id}/", {"source_org": "B"})
        self.assertEqual(response.status_code, 200)
        self.assert_moved_to_a()

    def test_transfer_college(self):
        self.fill_old_college()
        response = self.call(self.admin, "post", f"{API}/organisation/transfer/", {"from_id": "B", "to_id": "A"})
        self.assertEqual(response.status_code, 200)
        self.assert_moved_to_a()

    def test_blocked_transfer_moves_nobody(self):
        self.fill_old_college()
        with mock.patch(
            "api.dashboard.organisation.organisation_views.move_campus_score_data"
        ):
            response = self.call(self.admin, "post", f"{API}/organisation/transfer/", {"from_id": "B", "to_id": "A"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(UserOrganizationLink.objects.get(user=self.member).org_id, self.b.id)

    def test_transfer_to_itself_is_refused(self):
        response = self.call(self.admin, "post", f"{API}/organisation/transfer/", {"from_id": "A", "to_id": "A"})
        self.assertEqual(response.status_code, 400)
        self.assertTrue(Organization.objects.filter(pk=self.a.pk).exists())

    def test_deleting_a_used_college_or_its_district_is_refused(self):
        audit = {"created_by": self.admin, "updated_by": self.admin}
        country = Country.objects.create(id="c", name="c", **audit)
        state = State.objects.create(id="s", name="s", country=country, **audit)
        zone = Zone.objects.create(id="z", name="z", state=state, **audit)
        district = District.objects.create(id="d", name="d", zone=zone, **audit)
        Organization.objects.filter(pk=self.a.pk).update(district=district)
        self.submission()
        for path in ("organisation/institutes/delete/A/", "location/districts/d/", "location/zones/z/",
                     "location/states/s/", "location/countries/c/"):
            self.assertEqual(self.call(self.admin, "delete", f"{API}/{path}").status_code, 409, path)
        self.assertTrue(Organization.objects.filter(pk=self.a.pk).exists())

    def test_self_delete_with_a_claimed_meeting_is_refused(self):
        host = make_user("host")
        self.claimed_meeting(self.a, creator=host)
        self.assertEqual(self.call(host, "delete", f"{API}/profile/").status_code, 409)
        host.refresh_from_db()

    def delete_ig(self):
        Role.objects.get_or_create(
            title="IG", defaults={"id": "role-ig", "created_by": self.admin, "updated_by": self.admin})
        with mock.patch("api.dashboard.ig.dash_ig_view.media_service"):
            response = self.call(self.admin, "delete", f"{API}/ig/{self.ig.id}/")
        return response.status_code, InterestGroup.objects.exists(), Role.objects.filter(title="IG").exists()

    def link_ig(self, sub, **extra):
        CampusSubmissionIgLink.objects.create(
            submission=sub, ig=self.ig, created_by=self.lead, updated_by=self.lead, **extra)

    def test_ig_used_by_an_impact_project_submission(self):
        project = ImpactProject.objects.create(
            id="project", ig=self.ig, org=self.a, title="P", description="d",
            created_by=self.admin, updated_by=self.admin)
        sub = self.submission(kind="IP", status=Status.APPROVED, impact_project=project)
        self.assertEqual(self.delete_ig(), (409, True, True))
        sub.refresh_from_db()
        self.assertEqual(sub.impact_project_id, project.id)

    def test_ig_linked_to_a_submission(self):
        self.link_ig(self.submission())
        self.assertEqual(self.delete_ig(), (409, True, True))

    def test_ig_whose_circle_meeting_is_claimed(self):
        self.claimed_meeting(self.a)
        self.assertEqual(self.delete_ig(), (409, True, True))

    def test_ig_linked_only_to_a_deleted_draft(self):
        now = timezone.now()
        self.link_ig(self.submission(deleted_at=now), deleted_at=now)
        self.assertEqual(self.delete_ig(), (200, False, False))
