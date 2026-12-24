"""GET /api/v1/public/enablers/

Real tables in in-memory SQLite. Run with the SQLite environment only:

    DATABASE_ENGINE=django.db.backends.sqlite3 DATABASE_NAME=":memory:" \\
    DATABASE_USER= DATABASE_PASSWORD= DATABASE_HOST= DATABASE_PORT= \\
    python -m pytest api/common/tests/test_public_enablers.py \\
        -p no:cacheprovider --import-mode=importlib
"""
from unittest import mock

from django.test import override_settings
from django.urls import path
from django.utils import timezone
from rest_framework.test import APIClient

from api.common.common_views import PublicEnablerListAPI
from db.task import InterestGroup
from db.user import Role, User, UserRoleLink, UserSettings
from utils.tests.unmanaged_db import UnmanagedDbTestCase
from utils.tests.unmanaged_db import make_user as make_bare_user
from utils.types import RoleType

URL = "/api/v1/public/enablers/"
ENABLER = RoleType.ENABLER.value


def make_user(user_id, verified=None, is_public=True):
    """A user with a settings row; public unless told otherwise."""
    user = make_bare_user(user_id, verified)
    UserSettings.objects.create(user=user, is_public=is_public, created_by=user, updated_by=user)
    return user


@override_settings(SECURITY_DEFAULT_AUTH_MODE="enforce")
class PublicEnablerListTests(UnmanagedDbTestCase):
    MODELS = [User, Role, UserRoleLink, UserSettings, InterestGroup]

    def fetch(self, **params):
        response = APIClient().get(URL, params)
        self.assertEqual(response.status_code, 200)
        return response.json()["response"]

    def names(self, **params):
        return [row["full_name"] for row in self.fetch(**params)["data"]]

    def test_anonymous_gets_only_the_three_fields(self):
        make_user("asha", {ENABLER: True})
        with mock.patch.object(User, "profile_pic", new_callable=mock.PropertyMock, return_value="https://x/a.png"):
            data = self.fetch()["data"]
        self.assertEqual(
            data, [{"full_name": "asha", "muid": "asha@mulearn", "profile_pic": "https://x/a.png"}]
        )

    def test_missing_picture_is_null(self):
        make_user("asha", {ENABLER: True})
        self.assertIsNone(self.fetch()["data"][0]["profile_pic"])

    def test_only_verified_active_enablers(self):
        make_user("good", {ENABLER: True})
        make_user("unverified", {ENABLER: False})
        make_user("mentor", {RoleType.MENTOR.value: True})
        make_user("mixed", {ENABLER: False, RoleType.MENTOR.value: True})
        make_user("revoked", {ENABLER: True})
        UserRoleLink.objects.filter(user_id="revoked").update(is_active=False)
        make_user("suspended", {ENABLER: True})
        User.every.filter(id="suspended").update(suspended_at=timezone.now())
        self.assertEqual(self.names(), ["good"])

    def test_private_profiles_are_hidden(self):
        make_user("open", {ENABLER: True})
        make_user("private", {ENABLER: True}, is_public=False)
        make_bare_user("no_settings", {ENABLER: True})
        body = self.fetch()
        self.assertEqual([row["full_name"] for row in body["data"]], ["open"])
        self.assertEqual(body["pagination"]["count"], 1)
        # Search must not reveal them either.
        self.assertEqual(self.names(search="private"), [])
        self.assertEqual(self.names(search="no_settings@mulearn"), [])

    def test_going_private_removes_the_user_at_once(self):
        make_user("asha", {ENABLER: True})
        self.assertEqual(self.names(), ["asha"])
        UserSettings.objects.filter(user_id="asha").update(is_public=False)
        self.assertEqual(self.names(), [])

    def test_holding_the_role_twice_lists_the_user_once(self):
        user = make_user("asha", {ENABLER: True})
        UserRoleLink.objects.create(
            user=user, role=Role.objects.get(title=ENABLER), verified=True, created_by=user
        )
        body = self.fetch()
        self.assertEqual(len(body["data"]), 1)
        self.assertEqual(body["pagination"]["count"], 1)

    def test_pages_cover_everyone_once_even_with_equal_names(self):
        for i in range(5):
            make_user(f"u{i}", {ENABLER: True})
        User.objects.update(full_name="Same Name")
        muids = []
        for page in (1, 2, 3):
            body = self.fetch(pageIndex=page, perPage=2)
            muids += [row["muid"] for row in body["data"]]
        self.assertEqual(sorted(muids), [f"u{i}@mulearn" for i in range(5)])
        self.assertEqual(body["pagination"]["count"], 5)
        self.assertEqual(body["pagination"]["totalPages"], 3)

    def test_search_and_sort(self):
        for name in ("beena", "asha", "cyril"):
            make_user(name, {ENABLER: True})
        make_user("ashok", {ENABLER: False})
        self.assertEqual(self.names(), ["asha", "beena", "cyril"])
        self.assertEqual(self.names(sortBy="-full_name"), ["cyril", "beena", "asha"])
        self.assertEqual(self.names(search="ash"), ["asha"])

    def test_bad_paging_and_empty_list(self):
        self.assertEqual(self.fetch()["data"], [])
        make_user("asha", {ENABLER: True})
        self.assertEqual(self.names(pageIndex="abc", perPage="-1"), ["asha"])

    def test_query_count_does_not_grow_with_rows(self):
        for i in range(8):
            make_user(f"u{i}", {ENABLER: True})
        with self.assertNumQueries(2):  # count + page
            self.fetch(perPage=8)

    def test_documented_shape_matches_the_response(self):
        from drf_spectacular.generators import SchemaGenerator

        schema = SchemaGenerator(patterns=[
            path("api/v1/public/enablers/", PublicEnablerListAPI.as_view())
        ]).get_schema(request=None, public=True)

        def resolve(node):
            while "$ref" in node or "allOf" in node:
                node = node["allOf"][0] if "allOf" in node else (
                    schema["components"]["schemas"][node["$ref"].rsplit("/", 1)[1]]
                )
            return node

        content = schema["paths"][URL]["get"]["responses"]["200"]["content"]
        documented = resolve(resolve(content["application/json"]["schema"])["properties"]["response"])
        make_user("asha", {ENABLER: True})
        body = self.fetch()
        self.assertEqual(documented["type"], "object")
        self.assertEqual(set(documented["properties"]), set(body))
        pagination = resolve(documented["properties"]["pagination"])
        self.assertEqual(set(pagination["properties"]), set(body["pagination"]))
        row = resolve(documented["properties"]["data"]["items"])
        self.assertEqual(set(row["properties"]), set(body["data"][0]))
