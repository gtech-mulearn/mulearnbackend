"""Organisations without a district (organization.district_id is nullable).

The model declared district as required, so Django INNER JOINed it and dropped
these rows: the community list returned 6 of 38 while `count` still said 38.

Real tables in in-memory SQLite. Run with the SQLite environment only:

    DATABASE_ENGINE=django.db.backends.sqlite3 DATABASE_NAME=":memory:" \\
    DATABASE_USER= DATABASE_PASSWORD= DATABASE_HOST= DATABASE_PORT= \\
    python -m pytest api/dashboard/organisation/tests/test_org_without_district.py \\
        -p no:cacheprovider --import-mode=importlib
"""
import gzip
from types import SimpleNamespace

from rest_framework.test import APIClient

from api.dashboard.campus.dash_campus_helper import get_user_college_link
from api.dashboard.campus.serializers import CampusDetailsPublicSerializer, CampusDetailsSerializer
from api.dashboard.district.dash_district_serializer import DistrictDetailsSerializer
from api.dashboard.enabler.serializers import EnablerCampusListSerializer
from api.dashboard.zonal.dash_zonal_serializer import ZonalDetailsSerializer
from api.leaderboard.leaderboard_view import WadhwaniZonalLeaderboard
from api.leaderboard.serializers import CampusDetailsSerializer as LeaderboardCampusSerializer
from api.protected.organisation.serializer import InstitutesRetrivalSerializer, OrganisationSerializer
from db.organization import Country, District, OrgAffiliation, Organization, State, UserOrganizationLink, Zone
from db.task import KarmaActivityLog, TaskList, TaskType, Wallet
from db.user import DynamicRole, Role, User, UserRoleLink
from utils.tests.unmanaged_db import UnmanagedDbTestCase, bearer, make_user
from utils.types import RoleType

LIST = "/api/v1/dashboard/organisation/institutes/Community/"
LOCATION = ("district", "zone", "state", "country")


class OrgWithoutDistrictTests(UnmanagedDbTestCase):
    MODELS = [User, Role, UserRoleLink, DynamicRole, Organization, UserOrganizationLink,
              Wallet, TaskList, KarmaActivityLog]

    def setUp(self):
        super().setUp()
        self.client = APIClient(raise_request_exception=False)
        self.admin = make_user("admin", {RoleType.ADMIN.value: True})
        by = {"created_by": self.admin, "updated_by": self.admin}
        country = Country.objects.create(id="in", name="INDIA", **by)
        state = State.objects.create(id="kl", name="Kerala", country=country, **by)
        self.zone = Zone.objects.create(id="z1", name="Central", state=state, **by)
        self.district = District.objects.create(id="d1", name="Ernakulam", zone=self.zone, **by)

    def org(self, code, org_type="Community", district=None, karma=0):
        return Organization.objects.create(
            id=code, code=code, title=f"Org {code}", org_type=org_type, district=district,
            cached_total_karma=karma, created_by=self.admin, updated_by=self.admin,
        )

    def member(self, name, org, karma=0, roles=None):
        user = make_user(name, roles)
        Wallet.objects.create(user=user, karma=karma, created_by=self.admin, updated_by=self.admin)
        return UserOrganizationLink.objects.create(user=user, org=org, verified=True, created_by=self.admin)

    def get(self, url, user="admin", role=RoleType.ADMIN.value, **params):
        return self.client.get(url, params, HTTP_AUTHORIZATION=bearer(user, [role]))

    def codes(self, **params):
        body = self.get(LIST, **params).json()["response"]
        return [row["code"] for row in body["data"]], body["pagination"]["count"]

    # --- organisation endpoints -------------------------------------------

    def test_list_returns_every_row_it_counts(self):
        self.org("A", district=self.district, karma=5)
        self.org("B", karma=9)
        self.org("C")
        self.assertEqual(self.codes(), (["B", "A", "C"], 3))

    def test_location_is_null_not_missing(self):
        self.org("A", district=self.district)
        self.org("B")
        rows = {r["code"]: r for r in self.get(LIST).json()["response"]["data"]}
        self.assertEqual([rows["A"][k] for k in LOCATION], ["Ernakulam", "Central", "Kerala", "INDIA"])
        self.assertEqual([rows["B"][k] for k in LOCATION], [None] * 4)

    def test_pages_of_tied_orgs_cover_every_row_once(self):
        for i in range(7):
            self.org(f"T{i}")
        seen = [c for page in (1, 2, 3) for c in self.codes(perPage=3, pageIndex=page)[0]]
        self.assertEqual(sorted(seen), [f"T{i}" for i in range(7)])

    def test_default_order_breaks_karma_ties(self):
        for code in ("T1", "T3", "T2"):
            self.org(code)
        self.assertEqual(self.codes()[0], ["T3", "T2", "T1"])

    def test_search_and_sort_keep_orgs_without_district(self):
        self.org("A", district=self.district)
        self.org("B")
        self.assertEqual(self.codes(search="Org B"), (["B"], 1))
        self.assertEqual(self.codes(search="Ernakulam"), (["A"], 1))
        for sort in ("title", "district", "-zone", "country"):
            codes, count = self.codes(sortBy=sort)
            self.assertEqual((sorted(codes), count), (["A", "B"], 2), sort)

    def test_location_filters_still_exclude_them(self):
        self.org("A", district=self.district)
        self.org("B")
        for param, value in (("zone_id", "z1"), ("state_id", "kl"), ("country_id", "in")):
            self.assertEqual(self.codes(**{param: value}), (["A"], 1), param)

    def edit(self, code, **data):
        body = {"title": "Renamed", "code": code, "org_type": "Community", **data}
        return self.client.put(
            f"/api/v1/dashboard/organisation/institutes/edit/{code}/", body, format="json",
            HTTP_AUTHORIZATION=bearer("admin", [RoleType.ADMIN.value]),
        )

    def test_edit_saves_without_a_district(self):
        # Left out, null and "" (an empty form field) all mean no district.
        for code, data in (("B1", {}), ("B2", {"district": None}), ("B3", {"district": ""})):
            self.org(code)
            response = self.edit(code, **data)
            self.assertEqual(response.status_code, 200, (data, response.content))
            org = Organization.objects.get(code=code)
            self.assertEqual((org.title, org.district_id), ("Renamed", None), data)

    def test_edit_can_add_a_district(self):
        self.org("B")
        self.assertEqual(self.edit("B", district="d1").status_code, 200)
        self.assertEqual(Organization.objects.get(code="B").district_id, "d1")
        self.org("C")
        self.assertEqual(self.edit("C", district="nope").status_code, 400)

    def test_edit_cannot_drop_an_existing_district(self):
        self.org("A", district=self.district)
        for data in ({}, {"district": None}, {"district": ""}):
            self.assertEqual(self.edit("A", **data).status_code, 400, data)
        org = Organization.objects.get(code="A")
        self.assertEqual((org.title, org.district_id), ("Org A", "d1"))

    def test_district_still_required_for_new_orgs_and_new_colleges(self):
        response = self.client.post(
            "/api/v1/dashboard/organisation/institutes/create/",
            {"title": "New", "code": "N", "org_type": "Community"}, format="json",
            HTTP_AUTHORIZATION=bearer("admin", [RoleType.ADMIN.value]),
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Organization.objects.filter(code="N").exists())

        affiliation = OrgAffiliation.objects.create(
            id="af1", title="KTU", created_by=self.admin, updated_by=self.admin)
        self.org("B")
        response = self.edit("B", org_type="College", affiliation=affiliation.id)
        self.assertEqual(response.status_code, 400)
        self.assertIn("district", response.json()["message"])
        self.assertEqual(Organization.objects.get(code="B").org_type, "Community")

    def test_info_prefill_and_csv_include_them(self):
        self.org("B")
        base = "/api/v1/dashboard/organisation/institutes/"
        info = self.get(f"{base}info/B/").json()["response"]
        self.assertEqual([(o["code"], o["district_name"], o["country_name"]) for o in info], [("B", None, None)])
        prefill = self.get(f"{base}prefill/B/").json()["response"]
        self.assertEqual((prefill["code"], prefill["district_id"]), ("B", None))
        csv = self.get(f"{base}Community/csv/")
        self.assertIn("Org B", gzip.decompress(csv.content).decode())

    # --- other readers of org.district ------------------------------------

    def test_other_serializers_return_null(self):
        org = self.org("X", "College")
        link = SimpleNamespace(org=org, user=self.admin)
        for cls, field, obj in (
            (CampusDetailsPublicSerializer, "campus_zone", org),
            (CampusDetailsSerializer, "campus_zone", link),
            (LeaderboardCampusSerializer, "campus_zone", link),
            (EnablerCampusListSerializer, "zone", org),
            (InstitutesRetrivalSerializer, "district", org),
            (OrganisationSerializer, "district", org),
        ):
            serializer = cls()
            for name in list(serializer.fields):
                if name != field:
                    serializer.fields.pop(name)
            self.assertEqual(serializer.to_representation(obj), {field: None}, cls.__module__)

    def test_campus_link_is_found_for_a_college_without_district(self):
        self.member("stu", self.org("X", "College"))
        self.assertEqual(get_user_college_link("stu").org_id, "X")

    def test_district_and_zonal_leads_of_such_a_college_get_a_clear_error(self):
        org = self.org("X", "College")
        for area, role, paths in (
            ("district", RoleType.DISTRICT_CAMPUS_LEAD.value,
             ("district-details", "top-campus", "student-level", "student-details",
              "student-details/csv", "college-details", "college-details/csv")),
            ("zonal", RoleType.ZONAL_CAMPUS_LEAD.value,
             ("zonal-details", "top-districts", "student-level", "student-details",
              "student-details/csv", "college-details", "college-details/csv")),
        ):
            self.member(f"lead-{area}", org, roles={role: True})
            for path in paths:
                response = self.get(f"/api/v1/dashboard/{area}/{path}/", f"lead-{area}", role)
                self.assertEqual(response.status_code, 400, (area, path))
                self.assertIn("No college organization", str(response.json()), (area, path))

    def test_colleges_without_district_take_no_rank(self):
        self.member("rich", self.org("X", "College"), karma=999)
        link = self.member("stu", self.org("Y", "College", self.district), karma=1)
        self.assertEqual(ZonalDetailsSerializer().get_rank(link), 1)
        self.assertEqual(DistrictDetailsSerializer().get_rank(link), 1)

    def test_zone_leaderboard_has_no_nameless_zone(self):
        by = {"created_by": self.admin, "updated_by": self.admin}
        task_type = TaskType.objects.create(id="tt", title="T", **by)
        task = TaskList.objects.create(id="t1", hashtag="#w", title="W", type=task_type, **by)
        for name, org in (("s1", self.org("X", "College")), ("s2", self.org("Y", "College", self.district))):
            user = self.member(name, org, roles={RoleType.STUDENT.value: True}).user
            User.objects.filter(pk=user.pk).update(exist_in_guild=True)
            KarmaActivityLog.objects.create(
                user=user, task=task, karma=5, appraiser_approved=True,
                created_by=self.admin, updated_by=self.admin)
        self.assertEqual([z["zone_name"] for z in WadhwaniZonalLeaderboard._build(["#w"])], ["Central"])
