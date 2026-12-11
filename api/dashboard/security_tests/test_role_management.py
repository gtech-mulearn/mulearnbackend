"""Security audit C1 (P0.4): role management needs a DB-verified Admin, and
nobody grants, verifies or removes their own role links.

No database: `verified_role_titles` is mocked to play a token-only Admin (no
verified roles) or a verified Admin, and pytest-django blocks DB access, so a
refused request that reached the view body would fail the test.
"""
from datetime import datetime, timedelta, timezone
from unittest import mock

import jwt
import pytest
from rest_framework.test import APIRequestFactory

from api.dashboard.roles import dash_roles_views as roles
from api.dashboard.user import dash_user_views as users
from mulearnbackend.settings import SECRET_KEY

factory = APIRequestFactory()

ADMIN_ID = "admin-1"
OTHER_ID = "user-2"
ADMIN_TITLE = "Admins"


def token(user_id=ADMIN_ID, roles_=(ADMIN_TITLE,)):
    expiry = (datetime.now(timezone.utc) + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S%z")
    return jwt.encode(
        {"id": user_id, "muid": f"{user_id}@mulearn", "roles": list(roles_),
         "expiry": expiry, "tokenType": "access"},
        SECRET_KEY, algorithm="HS256",
    )


def call(view_cls, method, data=None, fmt="json", **kwargs):
    request = getattr(factory, method)(
        "/x/", data or {}, format=fmt, HTTP_AUTHORIZATION=f"Bearer {token()}"
    )
    return view_cls.as_view()(request, **kwargs)


@pytest.fixture
def token_only_admin():
    """Admin in the token, but no verified Admin link in the database."""
    with mock.patch("utils.permission.verified_role_titles", return_value=frozenset()) as m:
        yield m


@pytest.fixture
def verified_admin():
    with mock.patch("utils.permission.verified_role_titles", return_value=frozenset({ADMIN_TITLE})) as m:
        yield m


# Every role-management handler: (view, method, url kwargs)
ROLE_ENDPOINTS = [
    (roles.RoleAPI, "get", {}),
    (roles.RoleAPI, "post", {}),
    (roles.RoleAPI, "patch", {"roles_id": "r1"}),
    (roles.RoleAPI, "delete", {"roles_id": "r1"}),
    (roles.RoleManagementCSV, "get", {}),
    (roles.UserRoleSearchAPI, "get", {"role_id": "r1"}),
    (roles.UserRoleLinkManagement, "get", {"role_id": "r1"}),
    (roles.UserRoleLinkManagement, "put", {"role_id": "r1"}),
    (roles.UserRoleLinkManagement, "post", {"role_id": "r1"}),
    (roles.UserRoleLinkManagement, "patch", {"role_id": "r1"}),
    (roles.UserRole, "post", {}),
    (roles.UserRole, "delete", {}),
    (roles.RoleBaseTemplateAPI, "get", {}),
    (roles.UserRoleBulkAssignAPI, "post", {}),
    (users.UserVerificationAPI, "get", {}),
    (users.UserVerificationAPI, "patch", {"link_id": "l1"}),
    (users.UserVerificationAPI, "delete", {"link_id": "l1"}),
    (users.UserVerificationCSV, "get", {}),
]


def _id(p):
    return getattr(p, "__name__", str(p))


@pytest.mark.parametrize("view_cls,method,kwargs", ROLE_ENDPOINTS, ids=_id)
def test_C1_token_only_admin_is_refused(token_only_admin, view_cls, method, kwargs):
    response = call(view_cls, method, **kwargs)
    assert response.status_code == 400
    assert response.data["hasError"] is True
    token_only_admin.assert_called_once_with(ADMIN_ID)


# ---- a verified Admin still can't change their own role links ----

def test_C1_cannot_verify_own_role_link(verified_admin):
    own_link = mock.Mock(user_id=ADMIN_ID)
    with mock.patch.object(users, "UserRoleLink") as Link:
        Link.objects.get.return_value = own_link
        response = call(users.UserVerificationAPI, "patch", {"verified": True}, link_id="l1")
    assert response.status_code == 403
    own_link.save.assert_not_called()


def test_C1_cannot_delete_own_role_link(verified_admin):
    own_link = mock.Mock(user_id=ADMIN_ID)
    with mock.patch.object(users, "UserRoleLink") as Link:
        Link.objects.select_related.return_value.get.return_value = own_link
        response = call(users.UserVerificationAPI, "delete", link_id="l1")
    assert response.status_code == 403
    own_link.delete.assert_not_called()


def test_C1_can_delete_another_users_link(verified_admin):
    link = mock.Mock(user_id=OTHER_ID)
    link.role.title = "Mentor"
    with mock.patch.object(users, "UserRoleLink") as Link, \
            mock.patch.object(users, "transaction"), \
            mock.patch.object(users, "invalidate_verified_roles") as invalidate:
        Link.objects.select_related.return_value.get.return_value = link
        response = call(users.UserVerificationAPI, "delete", link_id="l1")
    assert response.status_code == 200
    link.delete.assert_called_once()
    invalidate.assert_called_once_with(OTHER_ID)


def test_C1_cannot_grant_self_a_role(verified_admin):
    response = call(roles.UserRole, "post", {"user_id": ADMIN_ID, "role_id": "r1"})
    assert response.status_code == 403


def test_C1_cannot_remove_own_role(verified_admin):
    response = call(roles.UserRole, "delete", {"user_id": ADMIN_ID, "role_id": "r1"})
    assert response.status_code == 403


@pytest.mark.parametrize("method", ["post", "patch"])
def test_C1_bulk_assign_refuses_list_with_caller(verified_admin, method):
    response = call(roles.UserRoleLinkManagement, method, {"users": [OTHER_ID, ADMIN_ID]}, role_id="r1")
    assert response.status_code == 403


def test_C1_excel_bulk_assign_skips_callers_own_row(verified_admin):
    rows = [
        {"muid": "muid", "role": "role"},  # header row, skipped by the view
        {"muid": "admin-1@mulearn", "role": ADMIN_TITLE},
        {"muid": "user-2@mulearn", "role": ADMIN_TITLE},
    ]
    with mock.patch.object(roles, "ImportCSV") as CSV, \
            mock.patch.object(roles, "User") as User, \
            mock.patch.object(roles, "Role") as Role, \
            mock.patch.object(roles, "UserRoleLink") as Link, \
            mock.patch.object(roles, "InternTeam") as Team, \
            mock.patch.object(roles.dash_roles_serializer, "UserRoleBulkAssignSerializer") as Ser, \
            mock.patch.object(roles, "DiscordWebhooks"), \
            mock.patch.object(roles, "invalidate_verified_roles"):
        CSV.return_value.read_excel_file.return_value = rows
        User.objects.filter.return_value.values.return_value = [
            {"id": ADMIN_ID, "muid": "admin-1@mulearn"},
            {"id": OTHER_ID, "muid": "user-2@mulearn"},
        ]
        Role.objects.filter.return_value.values.return_value = [{"id": "r-admin", "title": ADMIN_TITLE}]
        Link.objects.filter.return_value.values_list.return_value = []
        Team.objects.filter.return_value = []
        Ser.return_value.is_valid.return_value = True
        Ser.return_value.data = [{"user_id": OTHER_ID, "role_id": "r-admin"}]
        response = call(
            roles.UserRoleBulkAssignAPI, "post",
            {"user_roles_list": mock.Mock(name="file")}, fmt="multipart",
        )
    assert response.status_code == 200
    saved_rows = Ser.call_args.kwargs["data"]
    assert [r["user_id"] for r in saved_rows] == [OTHER_ID]
    failed = response.data["response"]["Failed"]
    assert any("own roles" in r.get("error", "") for r in failed)
