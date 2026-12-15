"""Security audit H25 (roadmap P0.14): global in-app announcements.

Creating Salt Mango Tree, Inspiration Station or Grab Your Superpowers content
notifies every user (Audience.all(), in-app and push). Before the fix any
content editor role (Associate, IG Lead, Zonal or District Campus Lead) sent
it, and the CSV bulk import sent one per row with no limit.

Now the announcement needs the Push Notifications capability (a verified
Admin, or a user or verified role granted it in dynamic management). Editors
without it still create content; it is just not announced.

No database is used: the DB edges (verified roles, dynamic access rows, model
writes) are mocked, and the real role and capability logic runs on top.
"""
from datetime import datetime, timedelta, timezone
from unittest import mock

import jwt
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIRequestFactory

from api.dashboard.media_content import views
from db.events import MediaContent
from mulearnbackend.settings import SECRET_KEY
from utils.types import ManagementType, RoleType

factory = APIRequestFactory()

USER_ID = "editor-1"
PUSH = ManagementType.PUSH_NOTIFICATIONS.value
CT = MediaContent.ContentType


def token(user_id=USER_ID, roles=("IG Lead",), expires_in=timedelta(minutes=15), token_type="access"):
    expiry = (datetime.now(timezone.utc) + expires_in).strftime("%Y-%m-%d %H:%M:%S%z")
    payload = {"id": user_id, "muid": "editor@mulearn", "roles": list(roles),
               "expiry": expiry, "tokenType": token_type}
    return jwt.encode(payload, SECRET_KEY, algorithm="HS256")


def call(view_cls, auth=None, data=None, fmt="json", path="/x/"):
    headers = {"HTTP_AUTHORIZATION": f"Bearer {auth}"} if auth else {}
    request = factory.post(path, data or {}, format=fmt, **headers)
    return view_cls.as_view()(request)


class World:
    """The DB edges: who holds which verified role, and who is granted what."""

    def __init__(self, monkeypatch):
        self.verified = {USER_ID: {RoleType.IG_LEAD.value}}
        self.grants = {PUSH: {"roles": [], "users": []}}
        self.created = []
        self.dispatch = mock.MagicMock()

        monkeypatch.setattr(
            "utils.permission.verified_role_titles",
            lambda user_id: frozenset(self.verified.get(user_id, set())),
        )
        monkeypatch.setattr(
            "utils.permission.get_dynamic_access",
            lambda type: self.grants.get(type, {"roles": [], "users": []}),
        )
        monkeypatch.setattr(views.NotificationService, "dispatch", self.dispatch)

        def create(**kwargs):
            record = MediaContent(**kwargs)
            self.created.append(record)
            return record

        def bulk_create(records, *a, **kw):
            self.created.extend(records)
            return records

        monkeypatch.setattr(MediaContent.objects, "create", create)
        monkeypatch.setattr(MediaContent.objects, "bulk_create", bulk_create)
        monkeypatch.setattr(MediaContent.objects, "bulk_update", lambda *a, **kw: 0)

    def dispatched_types(self):
        return [c.kwargs["notif_type"] for c in self.dispatch.call_args_list]


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


EPISODE = {"topic": "Ep 1", "campus": "CET", "date": "2027-01-10", "time": "18:00"}
GYS = {"title": "Session 1", "campus": "CET", "date": "2027-01-10", "time": "18:00"}

# (view, body, notification type it would send)
GLOBAL_CREATE = [
    (views.SaltMangoTreeListCreateAPI, EPISODE, "SALT_MANGO_TREE_ANNOUNCED"),
    (views.InspirationStationListCreateAPI, EPISODE, "INSPIRATION_STATION_ANNOUNCED"),
    (views.GrabYourSuperpowersListCreateAPI, GYS, "GRAB_YOUR_SUPERPOWERS_ANNOUNCED"),
]


def _id(param):
    return getattr(param, "__name__", None) if isinstance(param, type) else None


# ── Single create: who announces ────────────────────────────────────────────

@pytest.mark.parametrize("view_cls,body,_type", GLOBAL_CREATE, ids=_id)
@pytest.mark.parametrize("role", [
    RoleType.ASSOCIATE.value, RoleType.IG_LEAD.value,
    RoleType.ZONAL_CAMPUS_LEAD.value, RoleType.DISTRICT_CAMPUS_LEAD.value,
])
def test_editor_without_capability_creates_but_does_not_announce(world, view_cls, body, _type, role):
    world.verified[USER_ID] = {role}
    response = call(view_cls, auth=token(roles=(role,)), data=body)
    assert response.status_code == 200, response.data
    assert response.data["hasError"] is False
    assert len(world.created) == 1
    world.dispatch.assert_not_called()
    assert "not announced" in response.data["message"]["general"][0]


@pytest.mark.parametrize("view_cls,body,notif_type", GLOBAL_CREATE, ids=_id)
def test_verified_admin_announces_to_everyone(world, view_cls, body, notif_type):
    world.verified[USER_ID] = {RoleType.ADMIN.value}
    response = call(view_cls, auth=token(roles=(RoleType.ADMIN.value,)), data=body)
    assert response.status_code == 200, response.data
    world.dispatch.assert_called_once()
    kwargs = world.dispatch.call_args.kwargs
    assert kwargs["notif_type"] == notif_type
    assert kwargs["audience"].type == "ALL_USERS"
    assert kwargs["actor_id"] == USER_ID
    assert "not announced" not in response.data["message"]["general"][0]


@pytest.mark.parametrize("view_cls,body,_type", GLOBAL_CREATE, ids=_id)
def test_user_granted_push_capability_announces(world, view_cls, body, _type):
    world.grants[PUSH] = {"roles": [], "users": [USER_ID]}
    response = call(view_cls, auth=token(), data=body)
    assert response.status_code == 200, response.data
    world.dispatch.assert_called_once()


@pytest.mark.parametrize("view_cls,body,_type", GLOBAL_CREATE, ids=_id)
def test_verified_role_granted_push_capability_announces(world, view_cls, body, _type):
    world.grants[PUSH] = {"roles": [RoleType.IG_LEAD.value], "users": []}
    response = call(view_cls, auth=token(), data=body)
    assert response.status_code == 200, response.data
    world.dispatch.assert_called_once()


@pytest.mark.parametrize("view_cls,body,_type", GLOBAL_CREATE, ids=_id)
def test_capability_through_a_role_only_in_the_token_does_not_announce(world, view_cls, body, _type):
    """Associate is granted Push Notifications, and the token claims Associate,
    but the caller's only verified role is IG Lead."""
    world.grants[PUSH] = {"roles": [RoleType.ASSOCIATE.value], "users": []}
    auth = token(roles=(RoleType.IG_LEAD.value, RoleType.ASSOCIATE.value))
    response = call(view_cls, auth=auth, data=body)
    assert response.status_code == 200, response.data
    world.dispatch.assert_not_called()


@pytest.mark.parametrize("view_cls,body,_type", GLOBAL_CREATE, ids=_id)
def test_admin_only_in_the_token_does_not_announce(world, view_cls, body, _type):
    auth = token(roles=(RoleType.IG_LEAD.value, RoleType.ADMIN.value))
    response = call(view_cls, auth=auth, data=body)
    assert response.status_code == 200, response.data
    world.dispatch.assert_not_called()


@pytest.mark.parametrize("view_cls,body,_type", GLOBAL_CREATE, ids=_id)
def test_another_users_grant_does_not_announce(world, view_cls, body, _type):
    world.grants[PUSH] = {"roles": [], "users": ["someone-else"]}
    response = call(view_cls, auth=token(), data=body)
    assert response.status_code == 200, response.data
    world.dispatch.assert_not_called()


@pytest.mark.parametrize("view_cls,body,_type", GLOBAL_CREATE, ids=_id)
def test_a_different_capability_does_not_announce(world, view_cls, body, _type):
    world.grants["Manage Organization"] = {"roles": [], "users": [USER_ID]}
    response = call(view_cls, auth=token(), data=body)
    assert response.status_code == 200, response.data
    world.dispatch.assert_not_called()


@pytest.mark.parametrize("view_cls,body,_type", GLOBAL_CREATE, ids=_id)
def test_capability_is_checked_before_any_write(world, view_cls, body, _type, monkeypatch):
    """If the capability lookup fails, no record is left behind unannounced."""
    def broken(type):
        raise RuntimeError("dynamic access unavailable")
    monkeypatch.setattr("utils.permission.get_dynamic_access", broken)
    response = call(view_cls, auth=token(), data=body)
    assert response.status_code == 500
    assert "dynamic access" not in str(response.data)
    assert world.created == []
    world.dispatch.assert_not_called()


@pytest.mark.parametrize("view_cls,body,_type", GLOBAL_CREATE, ids=_id)
def test_invalid_body_does_not_create_or_announce(world, view_cls, body, _type):
    world.verified[USER_ID] = {RoleType.ADMIN.value}
    response = call(view_cls, auth=token(roles=(RoleType.ADMIN.value,)), data={"campus": "CET"})
    assert response.data["hasError"] is True
    assert world.created == []
    world.dispatch.assert_not_called()


# ── Single create: who may post at all (unchanged, guarded by issue 2) ──────

@pytest.mark.parametrize("view_cls,body,_type", GLOBAL_CREATE, ids=_id)
def test_role_only_in_the_token_cannot_create(world, view_cls, body, _type):
    world.verified[USER_ID] = set()
    response = call(view_cls, auth=token(roles=(RoleType.IG_LEAD.value,)), data=body)
    assert response.data["hasError"] is True
    assert world.created == []
    world.dispatch.assert_not_called()


@pytest.mark.parametrize("view_cls,body,_type", GLOBAL_CREATE, ids=_id)
@pytest.mark.parametrize("auth", [
    None,
    "expired",
    "refresh",
], ids=["anonymous", "expired", "refresh"])
def test_unauthenticated_cannot_create(world, view_cls, body, _type, auth):
    tokens = {
        None: None,
        "expired": token(expires_in=timedelta(minutes=-1)),
        "refresh": token(token_type="refresh"),
    }
    world.verified[USER_ID] = {RoleType.ADMIN.value}
    response = call(view_cls, auth=tokens[auth], data=body)
    assert response.status_code in (401, 403)
    assert world.created == []
    world.dispatch.assert_not_called()


# ── The notify helper itself ────────────────────────────────────────────────

@pytest.mark.parametrize("content_type", [
    CT.SALT_MANGO_TREE, CT.INSPIRATION_STATION, CT.GRAB_YOUR_SUPERPOWERS,
])
def test_helper_defaults_to_no_global_announcement(world, content_type):
    record = MediaContent(id="r1", content_type=content_type, title="T", campus="C")
    assert views._notify_new_media_content(record, USER_ID) is False
    world.dispatch.assert_not_called()


def test_office_hours_still_notify_their_interest_groups_without_capability(world):
    """Office Hours go to the tagged IGs' learners, not to everyone."""
    record = MediaContent(id="r1", content_type=CT.OFFICE_HOURS, title="T")
    assert views._notify_new_media_content(record, USER_ID, ["link-1"]) is True
    kwargs = world.dispatch.call_args.kwargs
    assert kwargs["notif_type"] == "OFFICE_HOURS_ANNOUNCED"
    assert kwargs["audience"].type == "MEDIA_CONTENT_IG"


def test_unknown_content_type_dispatches_nothing(world):
    record = MediaContent(id="r1", content_type="something_else", title="T")
    assert views._notify_new_media_content(record, USER_ID, can_announce_globally=True) is False
    world.dispatch.assert_not_called()


# ── Bulk import ─────────────────────────────────────────────────────────────

HEADER = "content_type,title,topic,campus,date,time\n"
SMT_ROW = "salt_mango_tree,,Ep,CET,2027-01-10,18:00\n"
GYS_ROW = "grab_your_superpowers,Sess,,CET,2027-01-10,18:00\n"
ISR_ROW = "inspiration_station,,Ep,CET,2027-01-10,18:00\n"
OH_ROW = "office_hours,Talk,,,10/01/2027,18:00\n"
BAD_ROW = "salt_mango_tree,,,,,\n"


def csv_file(body, name="import.csv"):
    return SimpleUploadedFile(name, (HEADER + body).encode("utf-8"), content_type="text/csv")


def bulk(auth, body):
    return call(views.MediaContentBulkImportAPI, auth=auth,
                data={"file": csv_file(body)}, fmt="multipart")


def test_bulk_without_capability_imports_but_announces_only_office_hours(world):
    response = bulk(token(), SMT_ROW + GYS_ROW + ISR_ROW + OH_ROW + BAD_ROW)
    assert response.status_code == 200, response.data
    data = response.data["response"]
    assert data["success_count"] == 4
    assert data["failed_count"] == 1
    assert data["announcements_skipped"] == 3
    assert len(world.created) == 4
    assert world.dispatched_types() == ["OFFICE_HOURS_ANNOUNCED"]
    assert "not announced" in response.data["message"]["general"][0]


def test_bulk_with_capability_announces_every_imported_row(world):
    world.grants[PUSH] = {"roles": [], "users": [USER_ID]}
    response = bulk(token(), SMT_ROW + GYS_ROW + ISR_ROW + OH_ROW + BAD_ROW)
    assert response.status_code == 200, response.data
    assert response.data["response"]["announcements_skipped"] == 0
    assert sorted(world.dispatched_types()) == sorted([
        "SALT_MANGO_TREE_ANNOUNCED", "GRAB_YOUR_SUPERPOWERS_ANNOUNCED",
        "INSPIRATION_STATION_ANNOUNCED", "OFFICE_HOURS_ANNOUNCED",
    ])
    assert "not announced" not in response.data["message"]["general"][0]


def test_bulk_failed_global_rows_are_not_counted_as_skipped(world):
    response = bulk(token(), BAD_ROW + OH_ROW)
    assert response.data["response"]["announcements_skipped"] == 0
    assert "not announced" not in response.data["message"]["general"][0]


def test_bulk_checks_the_capability_once_per_file(world, monkeypatch):
    calls = []
    real = views.request_has_capability

    def counting(request, management_type, **kw):
        calls.append(management_type)
        return real(request, management_type, **kw)

    monkeypatch.setattr(views, "request_has_capability", counting)
    bulk(token(), SMT_ROW * 20)
    assert calls == [PUSH]


def test_bulk_with_only_office_hours_skips_the_capability_check(world, monkeypatch):
    monkeypatch.setattr(views, "request_has_capability",
                        mock.MagicMock(side_effect=AssertionError("not needed")))
    response = bulk(token(), OH_ROW * 3)
    assert response.data["response"]["success_count"] == 3
    assert world.dispatched_types() == ["OFFICE_HOURS_ANNOUNCED"] * 3


def test_bulk_capability_failure_writes_nothing(world, monkeypatch):
    def broken(type):
        raise RuntimeError("dynamic access unavailable")
    monkeypatch.setattr("utils.permission.get_dynamic_access", broken)
    response = bulk(token(), SMT_ROW)
    assert response.status_code == 500
    assert world.created == []
    world.dispatch.assert_not_called()


def test_bulk_at_the_row_cap_is_accepted(world):
    world.grants[PUSH] = {"roles": [], "users": [USER_ID]}
    cap = views.MEDIA_CONTENT_BULK_IMPORT_MAX_ROWS
    response = bulk(token(), SMT_ROW * cap)
    assert response.data["hasError"] is False
    assert response.data["response"]["success_count"] == cap
    assert world.dispatch.call_count == cap


def test_bulk_over_the_row_cap_is_refused_before_any_write(world):
    world.grants[PUSH] = {"roles": [], "users": [USER_ID]}
    cap = views.MEDIA_CONTENT_BULK_IMPORT_MAX_ROWS
    response = bulk(token(), SMT_ROW * (cap + 1))
    assert response.data["hasError"] is True
    assert str(cap) in response.data["message"]["general"][0]
    assert world.created == []
    world.dispatch.assert_not_called()


def test_bulk_row_cap_ignores_blank_lines(world):
    """csv.DictReader skips empty lines, so they never count toward the cap."""
    cap = views.MEDIA_CONTENT_BULK_IMPORT_MAX_ROWS
    response = bulk(token(), (SMT_ROW + "\n") * cap)
    assert response.data["hasError"] is False
    assert response.data["response"]["success_count"] == cap


def test_bulk_over_cap_is_refused_without_reading_the_whole_file(world):
    """Rows past cap + 1 are never read: bad bytes there do not change the answer."""
    cap = views.MEDIA_CONTENT_BULK_IMPORT_MAX_ROWS
    raw = (HEADER + SMT_ROW * (cap + 1)).encode("utf-8") + b"\xff\xfe broken\n"
    upload = SimpleUploadedFile("import.csv", raw, content_type="text/csv")
    response = call(views.MediaContentBulkImportAPI, auth=token(),
                    data={"file": upload}, fmt="multipart")
    assert "more than" in response.data["message"]["general"][0]
    assert world.created == []


def test_bulk_role_only_in_the_token_cannot_import(world):
    world.verified[USER_ID] = set()
    response = bulk(token(), SMT_ROW)
    assert response.data["hasError"] is True
    assert world.created == []
    world.dispatch.assert_not_called()


def test_bulk_anonymous_cannot_import(world):
    response = call(views.MediaContentBulkImportAPI, data={"file": csv_file(SMT_ROW)}, fmt="multipart")
    assert response.status_code in (401, 403)
    assert world.created == []
