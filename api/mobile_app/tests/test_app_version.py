"""Mobile app version settings: the public GET and the Admin-only write.

The validation tests need no database. The endpoint tests create the
system_setting table (managed=False) in in-memory SQLite. Run ONLY with the
in-memory SQLite environment, never against a shared database:

DATABASE_ENGINE=django.db.backends.sqlite3 DATABASE_NAME=":memory:" \
DATABASE_USER= DATABASE_PASSWORD= DATABASE_HOST= DATABASE_PORT= \
  python -m pytest api/mobile_app/tests -q
"""
from datetime import datetime, timezone
from unittest import mock

import pytest
from django.urls import path, resolve
from drf_spectacular.generators import SchemaGenerator
from rest_framework.test import APIClient

from api.dashboard.feature.feature_views import AppVersionSettingsAPI
from api.mobile_app import versions
from api.mobile_app.views import AppVersionAPI
from db.settings import SystemSetting
from db.user import Role, User, UserRoleLink
from utils.tests.unmanaged_db import UnmanagedDbTestCase, bearer, make_user

PUBLIC_URL = "/api/v1/app/version/"
ADMIN_URL = "/api/v1/dashboard/feature/app-version/"
EMPTY = {p: {f: "" for f in versions.FIELDS} for p in versions.PLATFORMS}
PLAY_URL = "https://play.google.com/store/apps/details?id=org.mulearn.app"


def current(**platforms):
    """EMPTY with some platform fields filled in."""
    out = {p: dict(fields) for p, fields in EMPTY.items()}
    for platform, fields in platforms.items():
        out[platform].update(fields)
    return out


# ── validation (no database) ────────────────────────────────────────────────

@pytest.mark.parametrize("value,parsed", [
    ("1.4.0", (1, 4, 0)),
    ("0.0.1", (0, 0, 1)),
    ("10.20.300", (10, 20, 300)),
    ("1.4", None),
    ("1.4.0.1", None),
    ("v1.4.0", None),
    ("1.4.0+12", None),
    ("1.4.0-beta", None),
    ("1.4.0\n", None),
    ("1.x.0", None),
    ("", None),
])
def test_parse_version(value, parsed):
    assert versions.parse_version(value) == parsed


def test_valid_update_returns_only_changed_keys():
    stored = current(android={"latest_version": "1.3.0"})
    changes, general, fields = versions.validate_update(
        {"android": {"min_version": " 1.2.0 ", "latest_version": "1.3.0", "store_url": PLAY_URL}},
        stored,
    )
    assert general == [] and fields == {}
    assert changes == {
        "app_android_min_version": "1.2.0",
        "app_android_store_url": PLAY_URL,
    }


def test_empty_or_null_unsets():
    stored = current(ios={"min_version": "1.0.0", "store_url": "https://apps.apple.com/app/id1"})
    changes, general, _ = versions.validate_update({"ios": {"min_version": "", "store_url": None}}, stored)
    assert general == []
    assert changes == {"app_ios_min_version": "", "app_ios_store_url": ""}


def test_minimum_equal_to_latest_is_allowed():
    _, general, _ = versions.validate_update(
        {"android": {"min_version": "1.4.0", "latest_version": "1.4.0"}}, current()
    )
    assert general == []


def test_minimum_above_latest_is_refused_against_the_stored_latest():
    stored = current(android={"latest_version": "1.4.0"})
    changes, general, fields = versions.validate_update({"android": {"min_version": "1.10.0"}}, stored)
    assert "can't be above" in general[0]
    assert list(fields) == ["android"] and list(fields["android"]) == ["min_version"]


def test_versions_compare_numerically_not_as_text():
    # "1.10.0" > "1.9.0" numerically, though not as text.
    _, general, _ = versions.validate_update(
        {"ios": {"min_version": "1.9.0", "latest_version": "1.10.0"}}, current()
    )
    assert general == []


@pytest.mark.parametrize("body,field", [
    ({"android": {"min_version": "1.4"}}, "min_version"),
    ({"ios": {"latest_version": "latest"}}, "latest_version"),
    ({"android": {"latest_version": 140}}, "latest_version"),
    ({"android": {"store_url": "play.google.com/store"}}, "store_url"),
    ({"android": {"store_url": "javascript:alert(1)"}}, "store_url"),
    ({"ios": {"store_url": "ftp://apps.apple.com/app"}}, "store_url"),
    ({"ios": {"store_url": "https://apps.apple.com/" + "a" * 100}}, "store_url"),
])
def test_field_errors(body, field):
    changes, general, fields = versions.validate_update(body, current())
    platform = next(iter(body))
    assert general and fields[platform][field]


@pytest.mark.parametrize("body", [
    {},
    [],
    "android",
    {"web": {"min_version": "1.0.0"}},
    {"android": "1.0.0"},
    {"android": {"minimum": "1.0.0"}},
])
def test_shape_errors(body):
    _, general, _ = versions.validate_update(body, current())
    assert general


# ── endpoints (in-memory SQLite) ────────────────────────────────────────────

ADMIN = bearer("user-1", ["Admins"])
STUDENT = bearer("user-2", ["Student"])


class AppVersionEndpointTests(UnmanagedDbTestCase):
    # SystemSetting needs no other table. User is created so the test flush
    # can clear integration_authorization (managed, references user); roles are
    # read from verified role links, so those tables are needed too.
    MODELS = [User, Role, UserRoleLink, SystemSetting]

    def setUp(self):
        super().setUp()  # empties the tables and the (locmem) cache
        make_user("user-1", {"Admins": True})
        make_user("user-2", {"Student": True})
        self.api = APIClient()

    def put_row(self, key, value):
        now = datetime.now(timezone.utc)
        SystemSetting.objects.create(key=key, value=value, created_at=now, updated_at=now)

    def public_get(self, **headers):
        res = self.api.get(PUBLIC_URL, **headers)
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertFalse(body["hasError"])
        return body["response"]

    def admin_post(self, data, auth=ADMIN):
        return self.api.post(ADMIN_URL, data, format="json", HTTP_AUTHORIZATION=auth).json()

    def test_paths(self):
        self.assertIs(resolve(PUBLIC_URL).func.view_class, AppVersionAPI)
        self.assertIs(resolve(ADMIN_URL).func.view_class, AppVersionSettingsAPI)

    def test_public_get_unset_is_empty_strings_without_sign_in(self):
        self.assertEqual(self.public_get(), EMPTY)

    def test_public_get_ignores_a_stale_token(self):
        # The sign-in screen may still hold an expired or broken token.
        self.assertEqual(self.public_get(HTTP_AUTHORIZATION="Bearer not-a-token"), EMPTY)

    def test_public_get_returns_stored_values(self):
        self.put_row("app_android_min_version", "1.2.0")
        self.put_row("app_android_latest_version", "1.4.0")
        self.put_row("app_android_store_url", PLAY_URL)
        self.put_row("app_ios_latest_version", "1.3.1")
        self.put_row("grit_meter_enabled", "true")
        self.assertEqual(
            self.public_get(),
            current(
                android={"min_version": "1.2.0", "latest_version": "1.4.0", "store_url": PLAY_URL},
                ios={"latest_version": "1.3.1"},
            ),
        )

    def test_public_get_is_cached_and_saving_clears_it(self):
        self.assertEqual(self.public_get(), EMPTY)
        self.put_row("app_ios_latest_version", "9.9.9")  # bypasses the admin endpoint
        self.assertEqual(self.public_get(), EMPTY)  # still the cached answer

        res = self.admin_post({"android": {"latest_version": "1.4.0"}})
        self.assertFalse(res["hasError"], res)
        self.assertEqual(
            self.public_get(),
            current(android={"latest_version": "1.4.0"}, ios={"latest_version": "9.9.9"}),
        )

    def test_admin_save_partial_update_and_unset(self):
        res = self.admin_post({
            "android": {"min_version": "1.2.0", "latest_version": "1.4.0", "store_url": PLAY_URL},
            "ios": {"latest_version": "1.4.0"},
        })
        self.assertFalse(res["hasError"], res)
        self.assertEqual(res["response"]["android"]["min_version"], "1.2.0")

        # Only iOS min; Android untouched. Then unset Android's minimum.
        self.admin_post({"ios": {"min_version": "1.1.0"}})
        res = self.admin_post({"android": {"min_version": ""}})
        expected = current(
            android={"latest_version": "1.4.0", "store_url": PLAY_URL},
            ios={"min_version": "1.1.0", "latest_version": "1.4.0"},
        )
        self.assertEqual(res["response"], expected)
        self.assertEqual(self.public_get(), expected)
        self.assertEqual(SystemSetting.objects.get(key="app_android_min_version").value, "")

    def test_admin_get_returns_the_same_data(self):
        self.put_row("app_ios_store_url", "https://apps.apple.com/app/id1")
        res = self.api.get(ADMIN_URL, HTTP_AUTHORIZATION=STUDENT).json()
        self.assertFalse(res["hasError"])
        self.assertEqual(res["response"], current(ios={"store_url": "https://apps.apple.com/app/id1"}))

    def test_post_is_admin_only(self):
        res = self.admin_post({"android": {"latest_version": "1.4.0"}}, auth=STUDENT)
        self.assertTrue(res["hasError"])
        self.assertIn("required role", res["message"]["general"][0])

        res = self.api.post(ADMIN_URL, {"android": {"latest_version": "1.4.0"}}, format="json")
        self.assertNotEqual(res.status_code, 200)
        self.assertFalse(SystemSetting.objects.exists())

    def test_invalid_save_writes_nothing(self):
        self.admin_post({"android": {"latest_version": "1.4.0"}})
        self.assertEqual(self.public_get()["android"]["latest_version"], "1.4.0")

        res = self.admin_post({
            "android": {"min_version": "1.5.0"},  # above the stored latest
            "ios": {"latest_version": "2.0.0", "store_url": "apps.apple.com"},
        })
        self.assertTrue(res["hasError"])
        self.assertEqual(len(res["message"]["general"]), 2)
        self.assertIn("min_version", res["message"]["android"])
        self.assertIn("store_url", res["message"]["ios"])
        self.assertEqual(
            dict(SystemSetting.objects.exclude(value="").values_list("key", "value")),
            {"app_android_latest_version": "1.4.0"},
        )

    def test_save_checks_the_values_a_concurrent_save_stored(self):
        # This request read latest 3.0.0; meanwhile another Admin's save
        # lowered it to 1.5.0. Raising the minimum to 2.0.0 must be refused.
        self.put_row("app_android_min_version", "1.0.0")
        self.put_row("app_android_latest_version", "1.5.0")
        stale = current(android={"min_version": "1.0.0", "latest_version": "3.0.0"})
        with mock.patch.object(versions, "get_app_versions", return_value=stale):
            res = self.admin_post({"android": {"min_version": "2.0.0"}})
        self.assertTrue(res["hasError"], res)
        self.assertIn("can't be above the latest version (1.5.0)", res["message"]["general"][0])
        self.assertEqual(SystemSetting.objects.get(key="app_android_min_version").value, "1.0.0")

    def test_answer_read_before_a_save_is_not_served_after_it(self):
        real_read = versions.get_app_versions

        def read_then_save():
            old = real_read()  # this GET reads the settings,
            self.put_row("app_android_latest_version", "1.4.0")  # an Admin save commits
            versions.clear_cache()  # and clears the cache,
            return old  # then this GET caches what it read

        with mock.patch.object(versions, "get_app_versions", side_effect=read_then_save):
            self.assertEqual(self.public_get(), EMPTY)
        self.assertEqual(self.public_get(), current(android={"latest_version": "1.4.0"}))


def test_admin_endpoint_is_documented():
    schema = SchemaGenerator(
        patterns=[path("api/v1/dashboard/feature/app-version/", AppVersionSettingsAPI.as_view())]
    ).get_schema(request=None, public=True)
    operations = schema["paths"][ADMIN_URL]
    components = schema["components"]["schemas"]

    def resolve_ref(node):
        return components[node["$ref"].rsplit("/", 1)[1]] if "$ref" in node else node

    # Tags are set from the path by utils.spectacular's hook, which also wraps
    # 200 responses in the CustomResponse envelope.
    for method in ("get", "post"):
        ok = resolve_ref(operations[method]["responses"]["200"]["content"]["application/json"]["schema"])
        data = resolve_ref(ok["properties"]["response"])
        assert set(data["properties"]) == {"android", "ios"}
        assert set(resolve_ref(data["properties"]["ios"])["properties"]) == set(versions.FIELDS)

    body = resolve_ref(operations["post"]["requestBody"]["content"]["application/json"]["schema"])
    assert set(body["properties"]) == {"android", "ios"}
    assert not body.get("required")
    android = resolve_ref(body["properties"]["android"])
    assert set(android["properties"]) == set(versions.FIELDS)
    assert not android.get("required")
