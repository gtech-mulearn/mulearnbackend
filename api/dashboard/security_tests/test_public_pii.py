"""Personal data and meeting links on public endpoints (audit C5 + H18, P0.7).

Real tables in in-memory SQLite. Run with the SQLite environment only:

    DATABASE_ENGINE=django.db.backends.sqlite3 DATABASE_NAME=":memory:" \
    DATABASE_USER= DATABASE_PASSWORD= DATABASE_HOST= DATABASE_PORT= \
    python -m pytest api/dashboard/security_tests/test_public_pii.py \
        -p no:cacheprovider --import-mode=importlib
"""
import uuid
from datetime import timedelta
from unittest import mock

import jwt
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from api.calendar import calendar_view
from api.common import common_views
from api.dashboard.campus.session_views import CampusSessionListAPI
from api.dashboard.events import public_views
from api.dashboard.ig import dash_ig_view
from api.dashboard.mentor.serializers import SessionListSerializer
from api.dashboard.mentor.session_views import AvailableSessionListAPI
from api.launchpad import launchpad_views
from api.register.register_views import LearningCircleUserViewAPI
from db.events import Event, EventConnection
from db.integrations import Integration, IntegrationAuthorization
from db.launchpad import LaunchpadCompanies, LaunchpadRecruiters
from db.learning_circle import UserCircleLink
from db.mentor import MentorshipSession, MentorshipSessionUserLink
from db.organization import Country, District, Organization, State, UserOrganizationLink, Zone
from db.task import InterestGroup, KarmaActivityLog, TaskList, TaskType, UserIgLink, Wallet
from db.user import DynamicRole, DynamicUser, MentorScopeGrant, Role, User, UserRoleLink
from utils.tests.unmanaged_db import UnmanagedDbTestCase, bearer, make_user
from utils.types import ManagementType, RoleType

ADMIN = RoleType.ADMIN.value
LC_REPORTS = "LC Reports"  # ManagementType.LC_REPORTS; literal so the file imports on old code
factory = APIRequestFactory()
# Tables every test needs: users, their role links, capability grants.
BASE_MODELS = [User, Role, UserRoleLink, DynamicUser, DynamicRole]


def get(view_cls, auth=None, path="/x", data=None, headers=None, **kwargs):
    extra = {"HTTP_AUTHORIZATION": auth} if auth else {}
    for k, v in (headers or {}).items():
        extra[f"HTTP_{k.upper()}"] = v
    request = factory.get(path, data or {}, **extra)
    return view_cls.as_view()(request, **kwargs)


def post(view_cls, auth=None, data=None, headers=None):
    extra = {"HTTP_AUTHORIZATION": auth} if auth else {}
    for k, v in (headers or {}).items():
        extra[f"HTTP_{k.upper()}"] = v
    request = factory.post("/x", data or {}, format="json", **extra)
    return view_cls.as_view()(request)


def ok(response):
    return response.status_code == 200 and response.data.get("hasError") is False


def refused_login(response):
    """CustomizePermission refuses a missing or wrong-type token with 401/403."""
    return response.status_code in (401, 403)


DENIED = "You do not have permission to access this resource."


def passes_gate(view, auth):
    """True when the request got past the login and capability checks.

    The LC report queries ask for circle__name, but LearningCircle's field is
    `title`, so their bodies raise FieldError on any database (a separate,
    older bug). Reaching that error means the gate let the request through."""
    from django.core.exceptions import FieldError
    try:
        response = get(view, auth)
    except FieldError:
        return True
    return ok(response) or (
        not refused_login(response) and response.data.get("message", {}).get("general") != [DENIED]
    )


def launchpad_bearer(user_id, user_type, token_type="access"):
    expiry = (timezone.now() + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S%z")
    token = jwt.encode(
        {"id": user_id, "user_type": user_type, "expiry": expiry, "tokenType": token_type},
        settings.SECRET_KEY, algorithm="HS256",
    )
    return f"Bearer {token}"


def refresh_bearer(user_id):
    expiry = (timezone.now() + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S%z")
    token = jwt.encode(
        {"id": user_id, "expiry": expiry, "roles": [ADMIN], "tokenType": "refresh"},
        settings.SECRET_KEY, algorithm="HS256",
    )
    return f"Bearer {token}"


# ───────────────────────────── C5: LC reports ─────────────────────────────

LC_VIEWS = [
    common_views.LcReportAPI,
    common_views.LcReportDownloadAPI,
    common_views.LearningCircleEnrollment,
    common_views.LearningCircleEnrollmentCSV,
]


class LcReportGateTests(UnmanagedDbTestCase):
    MODELS = BASE_MODELS + [
        User, DynamicUser, DynamicRole, UserCircleLink, UserOrganizationLink,
        IntegrationAuthorization, Integration, KarmaActivityLog, TaskList,
    ]

    def setUp(self):
        super().setUp()
        self.admin = make_user("admin", {ADMIN: True})
        self.fake_admin = make_user("fake", {ADMIN: False})
        self.plain = make_user("plain")
        self.granted = make_user("granted")
        DynamicUser.objects.create(
            id=str(uuid.uuid4()), type=LC_REPORTS, user=self.granted,
            updated_by=self.admin, created_by=self.admin,
        )

    def _assert_denied(self, auth):
        for view in LC_VIEWS:
            response = get(view, auth)
            self.assertFalse(ok(response), f"{view.__name__} answered {auth!r}")
            self.assertEqual(response.data["message"]["general"], [DENIED], view.__name__)

    def test_anonymous_is_refused(self):
        for view in LC_VIEWS:
            self.assertTrue(refused_login(get(view)), view.__name__)

    def test_refresh_token_is_refused(self):
        for view in LC_VIEWS:
            self.assertTrue(refused_login(get(view, refresh_bearer("admin"))), view.__name__)

    def test_plain_user_is_refused(self):
        self._assert_denied(bearer("plain", []))

    def test_unverified_admin_claim_is_refused(self):
        self._assert_denied(bearer("fake", [ADMIN]))

    def test_verified_admin_is_allowed(self):
        for view in LC_VIEWS:
            self.assertTrue(passes_gate(view, bearer("admin", [ADMIN])), view.__name__)

    def test_lc_reports_grant_is_allowed(self):
        for view in LC_VIEWS:
            self.assertTrue(passes_gate(view, bearer("granted", [])), view.__name__)


class LcUserValidationTests(UnmanagedDbTestCase):
    MODELS = BASE_MODELS + [User, DynamicUser, DynamicRole]

    def setUp(self):
        super().setUp()
        self.admin = make_user("admin", {ADMIN: True})
        make_user("fake", {ADMIN: False})
        self.me = make_user("me")
        self.other = make_user("other")
        self.granted = make_user("granted")
        DynamicUser.objects.create(
            id=str(uuid.uuid4()), type=LC_REPORTS, user=self.granted,
            updated_by=self.admin, created_by=self.admin,
        )

    def lookup(self, auth, muid):
        return post(LearningCircleUserViewAPI, auth, headers={"muid": muid} if muid is not None else None)

    def test_anonymous_is_refused(self):
        response = self.lookup(None, self.other.muid)
        self.assertTrue(refused_login(response))
        self.assertNotIn(self.other.email, str(response.data))

    def test_user_can_look_up_themselves(self):
        response = self.lookup(bearer("me", []), self.me.muid)
        self.assertTrue(ok(response))
        self.assertEqual(response.data["response"]["email"], self.me.email)

    def test_padded_own_muid_still_works(self):
        response = self.lookup(bearer("me", []), f"  {self.me.muid}  ")
        self.assertTrue(ok(response))

    def test_user_cannot_look_up_someone_else(self):
        response = self.lookup(bearer("me", []), self.other.muid)
        self.assertFalse(ok(response))
        self.assertNotIn(self.other.email, str(response.data))

    def test_other_user_and_unknown_muid_look_the_same(self):
        other = self.lookup(bearer("me", []), self.other.muid)
        unknown = self.lookup(bearer("me", []), "nobody@mulearn")
        self.assertEqual(other.status_code, unknown.status_code)
        self.assertEqual(other.data, unknown.data)

    def test_missing_or_blank_muid_is_refused(self):
        for muid in (None, "", "   "):
            self.assertFalse(ok(self.lookup(bearer("me", []), muid)), repr(muid))

    def test_unverified_admin_claim_cannot_look_up_others(self):
        response = self.lookup(bearer("fake", [ADMIN]), self.other.muid)
        self.assertFalse(ok(response))

    def test_verified_admin_and_grantee_can_look_up_others(self):
        for auth in (bearer("admin", [ADMIN]), bearer("granted", [])):
            response = self.lookup(auth, self.other.muid)
            self.assertTrue(ok(response))
            self.assertEqual(response.data["response"]["email"], self.other.email)


# ─────────────────────── H18: Launchpad contact details ───────────────────────

class LaunchpadContactTests(UnmanagedDbTestCase):
    MODELS = BASE_MODELS + [User, LaunchpadCompanies, LaunchpadRecruiters]

    def setUp(self):
        super().setUp()
        make_user("admin", {ADMIN: True})
        make_user("fake", {ADMIN: False})
        make_user("plain")
        self.acme = self._company("acme")
        self.other_co = self._company("other")
        self.r1 = self._recruiter("r1", self.acme)
        self.r2 = self._recruiter("r2", self.acme)
        self.rx = self._recruiter("rx", self.other_co)

    @staticmethod
    def _company(name):
        return LaunchpadCompanies.objects.create(
            id=f"co-{name}", name=name, poc_name="poc", poc_role="hr",
            poc_email=f"poc@{name}.test", poc_phone="9999999999",
            username=name, password="x",
        )

    @staticmethod
    def _recruiter(name, company):
        return LaunchpadRecruiters.objects.create(
            id=f"rec-{name}", company=company, name=name,
            email=f"{name}@recruiter.test", phone="8888888888", password="x",
        )

    def company_info(self, auth, company):
        return post(launchpad_views.GetCompanyInfoAPI, auth, {"company_id": company.id})

    def recruiter_info(self, auth, recruiter):
        return post(launchpad_views.GetRecruiterInfoAPI, auth, {"recruiter_id": recruiter.id})

    def assert_company_hidden(self, response):
        self.assertTrue(ok(response))
        data = response.data["response"]
        self.assertEqual(data["name"], self.acme.name)
        self.assertIsNone(data["poc_email"])
        self.assertIsNone(data["poc_phone"])
        for rec in data["recruiters"]:
            self.assertIsNone(rec["email"])
            self.assertIsNone(rec["phone"])
            self.assertTrue(rec["name"])

    def assert_company_shown(self, response):
        self.assertTrue(ok(response))
        data = response.data["response"]
        self.assertEqual(data["poc_email"], self.acme.poc_email)
        self.assertEqual(data["poc_phone"], self.acme.poc_phone)
        self.assertEqual(
            sorted(r["email"] for r in data["recruiters"]),
            sorted([self.r1.email, self.r2.email]),
        )

    def test_company_contacts_hidden_from_outsiders(self):
        for auth in (
            None,
            bearer("plain", []),
            bearer("fake", [ADMIN]),
            launchpad_bearer(self.other_co.id, "company"),
            launchpad_bearer(self.rx.id, "recruiter"),
            launchpad_bearer(self.acme.id, "company", token_type="refresh"),
            launchpad_bearer(self.r1.id, "company"),          # recruiter id posing as a company
            launchpad_bearer(self.acme.id, "recruiter"),      # company id posing as a recruiter
            launchpad_bearer("co-deleted", "company"),
            "Bearer not-a-token",
        ):
            with self.subTest(auth=auth):
                self.assert_company_hidden(self.company_info(auth, self.acme))

    def test_company_contacts_shown_to_insiders(self):
        for auth in (
            launchpad_bearer(self.acme.id, "company"),
            launchpad_bearer(self.r1.id, "recruiter"),
            bearer("admin", [ADMIN]),
        ):
            with self.subTest(auth=auth):
                self.assert_company_shown(self.company_info(auth, self.acme))

    def test_recruiter_contacts_hidden_from_outsiders(self):
        for auth in (
            None,
            bearer("plain", []),
            bearer("fake", [ADMIN]),
            launchpad_bearer(self.other_co.id, "company"),
            launchpad_bearer(self.rx.id, "recruiter"),
            launchpad_bearer(self.r1.id, "recruiter", token_type="refresh"),
        ):
            with self.subTest(auth=auth):
                response = self.recruiter_info(auth, self.r1)
                self.assertTrue(ok(response))
                self.assertEqual(response.data["response"]["name"], self.r1.name)
                self.assertIsNone(response.data["response"]["email"])
                self.assertIsNone(response.data["response"]["phone"])

    def test_recruiter_contacts_shown_to_insiders(self):
        for auth in (
            launchpad_bearer(self.r1.id, "recruiter"),
            launchpad_bearer(self.r2.id, "recruiter"),
            launchpad_bearer(self.acme.id, "company"),
            bearer("admin", [ADMIN]),
        ):
            with self.subTest(auth=auth):
                response = self.recruiter_info(auth, self.r1)
                self.assertEqual(response.data["response"]["email"], self.r1.email)
                self.assertEqual(response.data["response"]["phone"], self.r1.phone)

    def test_unknown_ids_still_not_found(self):
        self.assertFalse(ok(post(launchpad_views.GetCompanyInfoAPI, None, {"company_id": "nope"})))
        self.assertFalse(ok(post(launchpad_views.GetRecruiterInfoAPI, None, {"recruiter_id": "nope"})))


class IGLeaderboardEmailTests(UnmanagedDbTestCase):
    MODELS = BASE_MODELS + [User, LaunchpadCompanies, LaunchpadRecruiters, KarmaActivityLog, TaskList, Wallet]

    def setUp(self):
        super().setUp()
        self.admin = make_user("admin", {ADMIN: True})
        make_user("fake", {ADMIN: False})
        self.learner = make_user("learner")
        company = LaunchpadCompanies.objects.create(
            id="co-acme", name="acme", poc_name="p", poc_role="r",
            poc_email="p@acme.test", poc_phone="1", username="acme", password="x",
        )
        self.recruiter = LaunchpadRecruiters.objects.create(
            id="rec-1", company=company, name="r", email="r@acme.test", phone="1", password="x",
        )
        ig = InterestGroup.objects.create(
            id="ig-1", name="Web", code="WEB", category="coder",
            updated_by=self.admin, created_by=self.admin,
        )
        task_type = TaskType.objects.create(
            id="tt-1", title="t", updated_by=self.admin, created_by=self.admin,
        )
        task = TaskList.objects.create(
            id="task-1", hashtag="#t", title="t", type=task_type, ig=ig,
            updated_by=self.admin, created_by=self.admin,
        )
        KarmaActivityLog.objects.create(
            id="kal-1", user=self.learner, karma=50, task=task, appraiser_approved=True,
            updated_by=self.admin, created_by=self.admin,
        )

    def board(self, auth, **params):
        response = get(launchpad_views.IGLeaderboardView, auth, data={"category": "coder", **params})
        self.assertTrue(ok(response))
        return response.data["response"]["data"]

    def test_anonymous_and_main_users_get_no_emails(self):
        for auth in (None, bearer("learner", []), bearer("fake", [ADMIN])):
            with self.subTest(auth=auth):
                rows = self.board(auth)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["muid"], self.learner.muid)
                self.assertIsNone(rows[0]["email"])

    def test_anonymous_cannot_search_by_email(self):
        self.assertEqual(self.board(None, search=self.learner.email), [])
        self.assertEqual(len(self.board(None, search=self.learner.muid)), 1)

    def test_recruiters_and_admins_get_emails(self):
        for auth in (launchpad_bearer(self.recruiter.id, "recruiter"), bearer("admin", [ADMIN])):
            with self.subTest(auth=auth):
                rows = self.board(auth)
                self.assertEqual(rows[0]["email"], self.learner.email)
                self.assertEqual(len(self.board(auth, search=self.learner.email)), 1)


# ─────────────────────────── H18: IG list emails ───────────────────────────

class IGListEmailTests(UnmanagedDbTestCase):
    MODELS = BASE_MODELS + [User]

    def setUp(self):
        super().setUp()
        make_user("member")
        self.built = []

        # Default False: the old view called _build() with no argument and got emails.
        def fake_build(strip_emails=False):
            self.built.append(strip_emails)
            return [{"leads": [{"muid": "x", **({} if strip_emails else {"email": "lead@x.test"})}]}]

        patcher = mock.patch.object(dash_ig_view.InterestGroupListApi, "_build", staticmethod(fake_build))
        patcher.start()
        self.addCleanup(patcher.stop)

    def listing(self, auth):
        response = get(dash_ig_view.InterestGroupListApi, auth)
        self.assertTrue(ok(response))
        return str(response.data["response"]["interestGroup"])

    def test_anonymous_gets_no_emails(self):
        self.assertNotIn("lead@x.test", self.listing(None))
        self.assertEqual(self.built, [True])

    def test_refresh_or_bad_token_counts_as_anonymous(self):
        for auth in (refresh_bearer("member"), "Bearer junk"):
            self.assertNotIn("lead@x.test", self.listing(auth))

    def test_logged_in_member_gets_emails(self):
        self.assertIn("lead@x.test", self.listing(bearer("member", [])))

    def test_cached_member_copy_never_reaches_anonymous(self):
        self.listing(bearer("member", []))          # fills the members cache
        self.assertNotIn("lead@x.test", self.listing(None))

    def test_old_shared_cache_key_is_not_served(self):
        cache.set("ig:list:dashboard", [{"leads": [{"email": "stale@x.test"}]}], 600)
        self.assertNotIn("stale@x.test", self.listing(None))

    def test_build_passes_strip_emails_to_the_serializer(self):
        mock.patch.stopall()
        seen = {}

        class FakeSerializer:
            def __init__(self, data, many, context):
                seen.update(context)
                self.data = []

        with mock.patch.object(dash_ig_view, "InterestGroup") as ig_model, \
                mock.patch.object(dash_ig_view, "get_ig_list_context", return_value={}), \
                mock.patch.object(dash_ig_view, "InterestGroupSerializer", FakeSerializer):
            ig_model.objects.filter.return_value.select_related.return_value \
                .prefetch_related.return_value.annotate.return_value = []
            dash_ig_view.InterestGroupListApi._build(strip_emails=True)
            self.assertIs(seen["strip_emails"], True)
            dash_ig_view.InterestGroupListApi._build(strip_emails=False)
            self.assertIs(seen["strip_emails"], False)


# ─────────────────────── H18: session meeting links ───────────────────────

def _location(admin):
    country = Country.objects.create(id="c1", name="India", updated_by=admin, created_by=admin)
    state = State.objects.create(id="s1", name="Kerala", country=country, updated_by=admin, created_by=admin)
    zone = Zone.objects.create(id="z1", name="South", state=state, updated_by=admin, created_by=admin)
    return District.objects.create(id="d1", name="Ekm", zone=zone, updated_by=admin, created_by=admin)


class SessionLinkTests(UnmanagedDbTestCase):
    MODELS = BASE_MODELS + [
        User, DynamicUser, DynamicRole, MentorshipSession, MentorshipSessionUserLink,
        InterestGroup, Organization, UserOrganizationLink, UserIgLink, MentorScopeGrant,
    ]

    def setUp(self):
        super().setUp()
        self.admin = make_user("admin", {ADMIN: True})
        make_user("fake", {ADMIN: False})
        self.joined = make_user("joined")
        self.creator = make_user("creator")
        self.requester = make_user("requester")
        self.stranger = make_user("stranger")
        district = _location(self.admin)
        self.ig = InterestGroup.objects.create(
            id="ig-1", name="Web", code="WEB", updated_by=self.admin, created_by=self.admin,
        )
        self.campus = Organization.objects.create(
            id="org-campus", title="Campus", code="CMP", org_type="College",
            district=district, updated_by=self.admin, created_by=self.admin,
        )
        self.company = Organization.objects.create(
            id="org-company", title="Co", code="CO", org_type="Company",
            district=district, updated_by=self.admin, created_by=self.admin,
        )
        for user in (self.joined, self.stranger):
            UserOrganizationLink.objects.create(
                id=f"uol-{user.id}", user=user, org=self.campus, verified=True, created_by=self.admin,
            )
            UserIgLink.objects.create(id=f"uig-{user.id}", user=user, ig=self.ig, created_by=self.admin)
        start = timezone.now() + timedelta(days=1)
        self.sessions = {}
        for kind, entity in (
            (MentorshipSession.SessionType.IG_SESSION, self.ig.id),
            (MentorshipSession.SessionType.CAMPUS_SESSION, self.campus.id),
            (MentorshipSession.SessionType.COMPANY_SESSION, self.company.id),
        ):
            for name in ("joined", "created", "requested", "other"):
                session = MentorshipSession.objects.create(
                    id=f"{kind}-{name}", session_type=kind, entity_id=entity,
                    title=name, starts_at=start, ends_at=start + timedelta(hours=1),
                    status=MentorshipSession.Status.SCHEDULED,
                    meeting_link=f"https://meet.test/{kind}-{name}",
                    created_by=self.creator if name == "created" else self.admin,
                    updated_by=self.admin,
                    requested_by=self.requester if name == "requested" else None,
                )
                self.sessions[(kind, name)] = session
                if name == "joined":
                    MentorshipSessionUserLink.objects.create(
                        id=f"link-{kind}", session=session, user=self.joined,
                        participant_role=MentorshipSessionUserLink.ParticipantRole.MENTEE,
                    )

    @staticmethod
    def links(response):
        data = response.data["response"]
        rows = data["data"] if "data" in data else [r for g in data.values() for r in g]
        return {row["id"]: row["meeting_link"] for row in rows}

    def calendar(self, view, auth, **kwargs):
        response = get(view, auth, **kwargs)
        self.assertTrue(ok(response))
        return self.links(response)

    def calendars(self, auth):
        merged = {}
        merged.update(self.calendar(calendar_view.IGMentorSessionCalendar, auth, ig_id=self.ig.id))
        merged.update(self.calendar(calendar_view.CampusMentorSessionCalendar, auth, campus_id=self.campus.id))
        merged.update(self.calendar(calendar_view.CompanySessionCalendar, auth, company_org_id=self.company.id))
        return merged

    def visible(self, links):
        return {sid for sid, link in links.items() if link}

    def test_calendars_hide_every_link_from_anonymous_and_strangers(self):
        for auth in (None, bearer("stranger", []), bearer("fake", [ADMIN]), refresh_bearer("admin")):
            with self.subTest(auth=auth):
                links = self.calendars(auth)
                self.assertEqual(len(links), 12)
                self.assertEqual(self.visible(links), set())

    def test_calendars_show_links_to_participants_creators_and_requesters(self):
        for user, name in (("joined", "joined"), ("creator", "created"), ("requester", "requested")):
            with self.subTest(user=user):
                expected = {s.id for (k, n), s in self.sessions.items() if n == name}
                self.assertEqual(self.visible(self.calendars(bearer(user, []))), expected)

    def test_calendars_show_every_link_to_verified_admin(self):
        self.assertEqual(len(self.visible(self.calendars(bearer("admin", [ADMIN])))), 12)

    def test_cancelled_sessions_stay_hidden_from_strangers(self):
        MentorshipSession.objects.update(status=MentorshipSession.Status.CANCELLED)
        links = self.calendar(
            calendar_view.IGMentorSessionCalendar, None, ig_id=self.ig.id, data={"status": "cancelled"},
        )
        self.assertEqual(len(links), 4)
        self.assertEqual(self.visible(links), set())

    def test_available_sessions_show_links_only_for_joined_sessions(self):
        response = get(AvailableSessionListAPI, bearer("joined", []), data={"perPage": 50})
        self.assertTrue(ok(response))
        links = self.links(response)
        self.assertEqual(len(links), 12)
        expected = {s.id for (k, n), s in self.sessions.items() if n == "joined"}
        self.assertEqual(self.visible(links), expected)

    def test_available_sessions_stranger_sees_no_company_links(self):
        links = self.links(get(AvailableSessionListAPI, bearer("stranger", []), data={"perPage": 50}))
        self.assertEqual(self.visible(links), set())

    def test_campus_list_hides_links_from_students(self):
        links = self.links(get(CampusSessionListAPI, bearer("joined", [])))
        self.assertEqual(len(links), 4)
        self.assertEqual(
            self.visible(links),
            {self.sessions[(MentorshipSession.SessionType.CAMPUS_SESSION, "joined")].id},
        )

    def test_links_shown_when_participant_row_differs_in_case(self):
        # MySQL compares these ids without regard to case, so a learner who
        # joined through an upper-case URL has a participant row whose
        # session_id is upper case while the session's own id is lower case
        # (or the other way round). SQLite compares case-sensitively, so the
        # participant query is made to return ids the way MySQL would.
        from utils import meeting_links

        real_filter = meeting_links.MentorshipSessionUserLink.objects.filter

        for change_case in (str.upper, str.lower, str.swapcase):
            with self.subTest(change_case=change_case.__name__):
                def mysql_like_filter(*args, **kwargs):
                    ids = list(real_filter(*args, **kwargs).values_list("session_id", flat=True))
                    rows = mock.Mock()
                    rows.values_list.return_value = [change_case(i) for i in ids]
                    return rows

                with mock.patch.object(
                    meeting_links.MentorshipSessionUserLink.objects, "filter", side_effect=mysql_like_filter,
                ):
                    links = self.calendars(bearer("joined", []))
                    available = self.links(
                        get(AvailableSessionListAPI, bearer("joined", []), data={"perPage": 50})
                    )
                expected = {s.id for (k, n), s in self.sessions.items() if n == "joined"}
                self.assertEqual(self.visible(links), expected)
                self.assertEqual(self.visible(available), expected)

    def test_creator_and_requester_matched_without_case(self):
        # Same MySQL behaviour for the creator / requester ids on the session
        # row. SQLite's FK check rejects a differently-cased user id, so the
        # helper is called directly with plain session objects.
        from types import SimpleNamespace
        from utils.meeting_links import CONTEXT_KEY, MeetingLinkPrivacyMixin, meeting_link_context

        class Base:
            def to_representation(self, instance):
                return {"meeting_link": instance.meeting_link}

        class Ser(MeetingLinkPrivacyMixin, Base):
            def __init__(self, context):
                self.context = context

        created = SimpleNamespace(id="S-CREATED", created_by_id="CREATOR", requested_by_id=None, meeting_link="c")
        requested = SimpleNamespace(id="s-requested", created_by_id="x", requested_by_id="Requester", meeting_link="r")
        other = SimpleNamespace(id="s-other", created_by_id="x", requested_by_id=None, meeting_link="o")
        sessions = [created, requested, other]

        for user, shown in (("creator", created), ("requester", requested)):
            with self.subTest(user=user):
                request = factory.get("/x", HTTP_AUTHORIZATION=bearer(user, []))
                context = meeting_link_context(request, sessions)
                self.assertIn(CONTEXT_KEY, context)
                ser = Ser(context)
                for session in sessions:
                    expected = session.meeting_link if session is shown else None
                    self.assertEqual(ser.to_representation(session)["meeting_link"], expected)

    def test_serializer_without_context_is_unchanged(self):
        session = self.sessions[(MentorshipSession.SessionType.IG_SESSION, "other")]
        data = SessionListSerializer(session).data
        self.assertEqual(data["meeting_link"], session.meeting_link)


# ─────────────────────────── H18: public events ───────────────────────────

class PublicEventTests(UnmanagedDbTestCase):
    MODELS = BASE_MODELS + [User, Event, EventConnection, Organization, InterestGroup, TaskList, Wallet]

    def setUp(self):
        super().setUp()
        self.admin = make_user("admin", {ADMIN: True})
        start = timezone.now() + timedelta(days=1)
        self.events = {}
        for name, scope, karma in (
            ("open", Event.Scope.GLOBAL, None),
            ("gated", Event.Scope.GLOBAL, 500),
            ("campus", Event.Scope.CAMPUS, None),
            ("company", Event.Scope.COMPANY, None),
            ("ig", Event.Scope.IG, None),
        ):
            self.events[name] = Event.objects.create(
                id=f"ev-{name}", title=name, slug=name,
                start_datetime=start, end_datetime=start + timedelta(hours=2),
                event_scope=scope, scope=scope, min_karma=karma,
                status=Event.Status.PUBLISHED, is_featured=True,
                venue_type="online", venue_online_link=f"https://meet.test/{name}",
                created_by=self.admin, updated_by=self.admin,
            )

    def rows(self, view):
        response = get(view)
        self.assertTrue(ok(response))
        return {row["id"]: row for row in response.data["response"]["data"]}

    def test_lists_show_only_global_events(self):
        for view in (public_views.PublicEventListAPI, public_views.PublicEventFeaturedAPI):
            with self.subTest(view=view.__name__):
                self.assertEqual(set(self.rows(view)), {"ev-open", "ev-gated"})

    def test_scope_filter_cannot_reach_scoped_events(self):
        response = get(public_views.PublicEventListAPI, data={"scope": "campus"})
        self.assertEqual(response.data["response"]["data"], [])

    def test_list_hides_online_link_of_karma_gated_events(self):
        for view in (public_views.PublicEventListAPI, public_views.PublicEventFeaturedAPI):
            rows = self.rows(view)
            self.assertEqual(rows["ev-open"]["venue"]["venue_online_link"], "https://meet.test/open")
            self.assertIsNone(rows["ev-gated"]["venue"]["venue_online_link"])

    def test_detail_of_scoped_event_is_not_found(self):
        for name in ("campus", "company", "ig"):
            response = get(public_views.PublicEventDetailAPI, event_id=f"ev-{name}")
            self.assertFalse(ok(response), name)
            self.assertNotIn("meet.test", str(response.data))

    def test_detail_of_global_event_still_works(self):
        response = get(public_views.PublicEventDetailAPI, event_id="ev-open")
        self.assertTrue(ok(response))
        self.assertEqual(response.data["response"]["venue"]["venue_online_link"], "https://meet.test/open")
        gated = get(public_views.PublicEventDetailAPI, event_id="ev-gated")
        self.assertIsNone(gated.data["response"]["venue"]["venue_online_link"])
