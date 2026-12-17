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

ADMIN_ID = "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
OTHER_ID = "f0e1d2c3-b4a5-4968-8776-655443322110"
ADMIN_TITLE = "Admins"


def token(user_id=ADMIN_ID, roles_=(ADMIN_TITLE,)):
    expiry = (datetime.now(timezone.utc) + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S%z")
    return jwt.encode(
        {"id": user_id, "muid": "caller@mulearn", "roles": list(roles_),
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
    assert response.status_code == 403  # P1.4: a refusal is 403, not 400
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


# Spellings of the caller's own id that a raw string compare would miss, but
# that the serializers / database resolve to the caller.
CALLER_SPELLINGS = [
    ADMIN_ID,
    f"  {ADMIN_ID}  ",            # padded: the serializer trims it
    ADMIN_ID.upper(),              # case: the DB compares ids without case
    ADMIN_ID.replace("-", ""),     # no hyphens: UUIDField normalises it
]


def _user_role_serializer(target_id):
    ser = mock.Mock()
    ser.is_valid.return_value = True
    ser.validated_data = {"user": {"id": target_id.strip()}}
    return ser


@pytest.mark.parametrize("target", CALLER_SPELLINGS, ids=["plain", "padded", "upper", "no_hyphens"])
def test_C1_cannot_grant_self_a_role_in_any_spelling(verified_admin, target):
    ser = _user_role_serializer(target)
    with mock.patch.object(roles.dash_roles_serializer, "UserRoleCreateSerializer", return_value=ser), \
            mock.patch.object(roles, "User") as User:
        # the database resolves the id to the caller's canonical id
        User.objects.filter.return_value.values_list.return_value.first.return_value = ADMIN_ID
        response = call(roles.UserRole, "post", {"user_id": target, "role_id": "r1"})
    assert response.status_code == 403
    ser.save.assert_not_called()


def test_C1_grant_to_other_user_clears_the_saved_users_cache(verified_admin):
    """Review fix: the cache key is the resolved id, not the padded request value."""
    ser = _user_role_serializer(f"  {OTHER_ID}  ")
    with mock.patch.object(roles.dash_roles_serializer, "UserRoleCreateSerializer", return_value=ser), \
            mock.patch.object(roles, "User") as User, \
            mock.patch.object(roles, "DiscordWebhooks"), \
            mock.patch.object(roles, "invalidate_verified_roles") as invalidate:
        User.objects.filter.return_value.values_list.return_value.first.return_value = OTHER_ID
        response = call(roles.UserRole, "post", {"user_id": f"  {OTHER_ID}  ", "role_id": "r1"})
    assert response.status_code == 200
    ser.save.assert_called_once()
    invalidate.assert_called_once_with(OTHER_ID)


@pytest.mark.parametrize("target", CALLER_SPELLINGS, ids=["plain", "padded", "upper", "no_hyphens"])
def test_C1_cannot_remove_own_role_in_any_spelling(verified_admin, target):
    link = mock.Mock()
    link.user.id = ADMIN_ID  # owner as loaded from the database
    with mock.patch.object(roles, "UserRoleLink") as Link:
        Link.objects.select_related.return_value.get.return_value = link
        response = call(roles.UserRole, "delete", {"user_id": target, "role_id": "r1"})
    assert response.status_code == 403
    link.delete.assert_not_called()


def _bulk_assign(data, fmt, caller_resolved):
    ser = mock.Mock()
    ser.is_valid.return_value = True
    resolved_users = mock.Mock()
    resolved_users.filter.return_value.exists.return_value = caller_resolved
    ser.validated_data = {"users": resolved_users}
    ser.save.return_value = ([], mock.Mock(title=ADMIN_TITLE))
    with mock.patch.object(roles.dash_roles_serializer, "RoleAssignmentSerializer", return_value=ser) as Ser, \
            mock.patch.object(roles, "Role") as Role, \
            mock.patch.object(roles, "invalidate_verified_roles"):
        Role.objects.filter.return_value.first.return_value = mock.Mock(title=ADMIN_TITLE)
        response = call(roles.UserRoleLinkManagement, "post", data, fmt=fmt, role_id="r1")
    return response, ser, Ser


@pytest.mark.parametrize("users", [
    [OTHER_ID, ADMIN_ID],
    [OTHER_ID, ADMIN_ID.replace("-", "")],
    [OTHER_ID, ADMIN_ID.upper()],
], ids=["plain", "no_hyphens", "upper"])
def test_C1_bulk_assign_refuses_when_caller_is_among_resolved_users(verified_admin, users):
    response, ser, _ = _bulk_assign({"users": users}, "json", caller_resolved=True)
    assert response.status_code == 403
    ser.save.assert_not_called()
    # the check runs on the users the serializer resolved, against the caller
    ser.validated_data["users"].filter.assert_called_once_with(pk=ADMIN_ID)


@pytest.mark.parametrize("order", [[ADMIN_ID, OTHER_ID], [OTHER_ID, ADMIN_ID]], ids=["caller_first", "caller_last"])
def test_C1_bulk_assign_multipart_passes_every_users_value_to_the_check(verified_admin, order):
    response, ser, Ser = _bulk_assign({"users": order}, "multipart", caller_resolved=True)
    assert response.status_code == 403
    ser.save.assert_not_called()
    sent = Ser.call_args.kwargs["data"]
    assert sent.getlist("users") == order


def test_C1_bulk_assign_to_others_still_works(verified_admin):
    response, ser, _ = _bulk_assign({"users": [OTHER_ID]}, "json", caller_resolved=False)
    assert response.status_code == 200
    ser.save.assert_called_once()


@pytest.mark.parametrize("fmt", ["json", "multipart"])
@pytest.mark.parametrize("order", [[ADMIN_ID, OTHER_ID], [OTHER_ID, ADMIN_ID]], ids=["caller_first", "caller_last"])
def test_C1_bulk_remove_refuses_when_caller_is_among_db_users(verified_admin, fmt, order):
    with mock.patch.object(roles, "Role"), mock.patch.object(roles, "UserRoleLink") as Link:
        links = Link.objects.filter.return_value
        links.values_list.return_value = [OTHER_ID, ADMIN_ID]  # owners loaded from the DB
        response = call(roles.UserRoleLinkManagement, "patch", {"users": order}, fmt=fmt, role_id="r1")
    assert response.status_code == 403
    links.delete.assert_not_called()
    # every value reaches the lookup, not only the last repeated one
    assert Link.objects.filter.call_args.kwargs["user__pk__in"] == order


def test_C1_intern_bulk_assign_refuses_when_caller_is_found(verified_admin):
    team = mock.Mock(is_active=True)
    with mock.patch.object(roles, "Role") as Role, \
            mock.patch.object(roles, "InternTeam") as Team, \
            mock.patch.object(roles, "User") as User, \
            mock.patch.object(roles, "import_intern") as import_intern:
        Role.objects.filter.return_value.first.return_value = mock.Mock(title="Intern")
        Team.objects.filter.return_value.first.return_value = team
        User.objects.filter.return_value.only.return_value = [
            mock.Mock(id=OTHER_ID), mock.Mock(id=ADMIN_ID),
        ]
        response = call(
            roles.UserRoleLinkManagement, "post",
            {"users": [OTHER_ID, ADMIN_ID.upper()], "team_id": "t1"}, role_id="r1",
        )
    assert response.status_code == 403
    import_intern.assert_not_called()


def test_C1_excel_bulk_assign_skips_callers_own_row(verified_admin):
    rows = [
        {"muid": "muid", "role": "role"},  # header row, skipped by the view
        {"muid": "caller@mulearn", "role": ADMIN_TITLE},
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
            {"id": ADMIN_ID, "muid": "caller@mulearn"},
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
