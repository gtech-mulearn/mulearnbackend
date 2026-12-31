"""Security audit P0.6 (C3, C4, H10, H11, M11, M13): endpoints that had no
authentication or no role check.

No database is used. pytest-django blocks DB access, so a guarded view whose
body ran would fail the test. That proves the guard stopped the request first.
"""
from datetime import datetime, timedelta, timezone
from unittest import mock

import jwt
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIRequestFactory

from api.dashboard.achievement import achievement_views as ach
from api.dashboard.discord_moderator import discord_mod_views as dmod
from api.dashboard.organisation import organisation_views as org
from api.dashboard.profile import profile_view
from api.dashboard.user import dash_user_views
from mulearnbackend.settings import SECRET_KEY

factory = APIRequestFactory()

USER_ID = "user-1"
MUID = "user-1@mulearn"


def token(user_id=USER_ID, muid=MUID, roles=("Student",), expires_in=timedelta(minutes=15)):
    expiry = (datetime.now(timezone.utc) + expires_in).strftime("%Y-%m-%d %H:%M:%S%z")
    payload = {"id": user_id, "muid": muid, "roles": list(roles), "expiry": expiry, "tokenType": "access"}
    return jwt.encode(payload, SECRET_KEY, algorithm="HS256")


def call(view_cls, method, path="/x/", auth=None, data=None, fmt="json", **kwargs):
    headers = {"HTTP_AUTHORIZATION": f"Bearer {auth}"} if auth else {}
    request = getattr(factory, method)(path, data or {}, format=fmt, **headers)
    return view_cls.as_view()(request, **kwargs)


@pytest.fixture
def no_capability():
    """A logged-in user who is not a verified Admin and holds no capability."""
    with mock.patch("utils.permission.has_capability", return_value=False) as m, \
            mock.patch("utils.permission.verified_role_titles", return_value=frozenset()):
        yield m


@pytest.fixture
def has_capability():
    with mock.patch("utils.permission.has_capability", return_value=True) as m, \
            mock.patch("utils.permission.verified_role_titles", return_value=frozenset()):
        yield m


# (view class, method, url kwargs, capability)
ADMIN_ENDPOINTS = [
    (org.TransferAPI, "post", {}, "Manage Organization"),
    (org.OrganizationKarmaTypeGetPostPatchDeleteAPI, "post", {}, "Manage Organization"),
    (org.OrganizationKarmaLogGetPostPatchDeleteAPI, "post", {}, "Manage Organization"),
    (dmod.TaskList, "get", {}, "Discord Moderation"),
    (dmod.PendingTasks, "get", {}, "Discord Moderation"),
    (dmod.LeaderBoard, "get", {}, "Discord Moderation"),
    (ach.AchievementCreateAPIView, "post", {}, "Achievement Management"),
    (ach.AchievementUpdateAPIView, "put", {"achievement_id": "a1"}, "Achievement Management"),
    (ach.AchievementDeleteAPIView, "delete", {"achievement_id": "a1"}, "Achievement Management"),
    (ach.AchievementRuleListAPIView, "get", {}, "Achievement Management"),
    (ach.AchievementRuleCreateAPIView, "post", {}, "Achievement Management"),
    (ach.AchievementRuleDetailAPIView, "get", {"rule_id": "r1"}, "Achievement Management"),
    (ach.AchievementRuleDetailAPIView, "patch", {"rule_id": "r1"}, "Achievement Management"),
    (ach.AchievementRuleDeactivateAPIView, "post", {"rule_id": "r1"}, "Achievement Management"),
    (ach.AchievementRuleActivateAPIView, "post", {"rule_id": "r1"}, "Achievement Management"),
    (ach.SimulateRulesAPIView, "get", {"muid": "m"}, "Achievement Management"),
    (ach.DebugAchievementAPIView, "get", {"muid": "m", "achievement_id": "a1"}, "Achievement Management"),
    (ach.ManualIssueAPIView, "post", {}, "Achievement Management"),
    (ach.RevokeAchievementAPIView, "post", {}, "Achievement Management"),
    (ach.AuditLogAPIView, "get", {"muid": "m"}, "Achievement Management"),
    (ach.AchievementIssueBulkAPIView, "post", {}, "Achievement Management"),
    (ach.AchievementBulkImportTemplateAPIView, "get", {}, "Achievement Management"),
    (ach.AchievementLogListAPIView, "get", {}, "Achievement Management"),
]

LOGIN_ENDPOINTS = [
    (ach.AchievementListAPIView, "get", {}),
    (ach.UserAchievementsIssueAPIView, "post", {}),
    (ach.EligibleAchievementsAPIView, "get", {}),
    (ach.ClaimAchievementAPIView, "post", {"achievement_id": "a1"}),
    (ach.UserProgressAPIView, "get", {}),
    (dash_user_views.UserProfilePictureView, "post", {}),
    (dash_user_views.UserProfilePictureView, "patch", {}),
    (profile_view.UsertermAPI, "post", {"muid": MUID}),
    (profile_view.UsertermAPI, "get", {"muid": MUID}),
]


def _id(param):
    return getattr(param, "__name__", str(param))


@pytest.mark.parametrize("view_cls,method,kwargs,_cap", ADMIN_ENDPOINTS, ids=_id)
def test_admin_endpoint_rejects_anonymous(view_cls, method, kwargs, _cap):
    response = call(view_cls, method, **kwargs)
    assert response.status_code in (401, 403)


@pytest.mark.parametrize("view_cls,method,kwargs,_cap", ADMIN_ENDPOINTS, ids=_id)
def test_admin_endpoint_rejects_expired_token(view_cls, method, kwargs, _cap):
    response = call(view_cls, method, auth=token(expires_in=timedelta(minutes=-1)), **kwargs)
    assert response.status_code in (401, 403)


@pytest.mark.parametrize("view_cls,method,kwargs,cap", ADMIN_ENDPOINTS, ids=_id)
def test_admin_endpoint_rejects_plain_user(no_capability, view_cls, method, kwargs, cap):
    response = call(view_cls, method, auth=token(), **kwargs)
    assert response.status_code == 403  # P1.4: a refusal is 403, not 400
    assert response.data["hasError"] is True
    no_capability.assert_called_once()
    user_id, _roles, management_type = no_capability.call_args.args
    assert user_id == USER_ID
    assert management_type == cap


def test_token_only_admin_role_is_not_enough(no_capability):
    """An Admin role that is only in the token (not verified in the DB) is
    refused: has_capability decides from DB-verified roles."""
    response = call(org.TransferAPI, "post", auth=token(roles=("Admins",)))
    assert response.status_code == 403  # P1.4: a refusal is 403, not 400
    no_capability.assert_called_once()


@pytest.mark.parametrize("view_cls,method,kwargs", LOGIN_ENDPOINTS, ids=_id)
def test_login_endpoint_rejects_anonymous(view_cls, method, kwargs):
    response = call(view_cls, method, **kwargs)
    assert response.status_code in (401, 403)


@pytest.mark.parametrize("view_cls,method,kwargs", LOGIN_ENDPOINTS, ids=_id)
def test_login_endpoint_rejects_expired_token(view_cls, method, kwargs):
    response = call(view_cls, method, auth=token(expires_in=timedelta(minutes=-1)), **kwargs)
    assert response.status_code in (401, 403)


def test_C3_transfer_runs_for_capability_holder(has_capability):
    from_org, to_org = mock.Mock(), mock.Mock()
    with mock.patch.object(org, "Organization") as Org, \
            mock.patch.object(org, "transaction", mock.MagicMock()), \
            mock.patch.object(org, "move_campus_score_data") as move, \
            mock.patch.object(org, "UserOrganizationLink") as Link:
        Org.objects.filter.return_value.first.side_effect = [from_org, to_org]
        response = call(org.TransferAPI, "post", auth=token(), data={"from_id": "A", "to_id": "B"})
    assert response.status_code == 200
    Link.objects.filter.assert_called_once_with(org=from_org)
    move.assert_called_once_with(from_org, to_org)
    from_org.delete.assert_called_once()


@pytest.mark.parametrize("method", ["post", "get"])
def test_M13_userterm_refuses_other_users_muid(method):
    response = call(profile_view.UsertermAPI, method, auth=token(), muid="victim@mulearn")
    assert response.status_code == 403


def _png_bytes():
    from io import BytesIO
    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (2, 2)).save(buf, format="PNG")
    return buf.getvalue()


def test_H10_profile_picture_uses_token_user_not_body():
    pic = SimpleUploadedFile("p.png", _png_bytes(), content_type="image/png")
    with mock.patch.object(dash_user_views, "User") as User, \
            mock.patch.object(dash_user_views, "FileSystemStorage") as FS:
        User.objects.filter.return_value.first.return_value = mock.Mock(id=USER_ID)
        FS.return_value.exists.return_value = False
        FS.return_value.save.side_effect = lambda name, f: name
        FS.return_value.url.side_effect = lambda name: f"/media/{name}"
        response = call(
            dash_user_views.UserProfilePictureView, "post", auth=token(),
            data={"user_id": "victim-id", "profile": pic}, fmt="multipart",
        )
    assert response.status_code == 200
    User.objects.filter.assert_called_once_with(id=USER_ID)
    saved_name = FS.return_value.save.call_args.args[0]
    assert saved_name == f"user/profile/{USER_ID}.png"


def test_H10_profile_picture_rejects_non_image_bytes():
    fake = SimpleUploadedFile("p.png", b"<html>not an image</html>", content_type="image/png")
    with mock.patch.object(dash_user_views, "User") as User, \
            mock.patch.object(dash_user_views, "FileSystemStorage") as FS:
        User.objects.filter.return_value.first.return_value = mock.Mock(id=USER_ID)
        response = call(
            dash_user_views.UserProfilePictureView, "post", auth=token(),
            data={"profile": fake}, fmt="multipart",
        )
    assert response.status_code == 400
    FS.return_value.save.assert_not_called()
