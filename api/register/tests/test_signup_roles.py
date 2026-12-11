"""Security audit C1: signup must not accept privileged roles.

Behaviour tests run the real RegisterSerializer validation on real (unsaved)
Role objects. No database is used: pytest-django blocks DB access, and the
role lookup is backed by an in-memory table that returns ANY role by id, the
way the old unrestricted queryset did. So the result depends on the
serializer's own check, not on the lookup. Only the email uniqueness check
(a DB query, unrelated to roles) is stubbed.
"""
from unittest import mock

import pytest
from rest_framework import relations

from api.register.serializers import SIGNUP_ROLE_TITLES, RegisterSerializer, UserSerializer
from db.user import Role
from utils.types import RoleType

PRIVILEGED_ROLES = [
    RoleType.ADMIN,
    RoleType.FELLOW,
    RoleType.ASSOCIATE,
    RoleType.TECH_TEAM,
    RoleType.CAMPUS_LEAD,
    RoleType.ZONAL_CAMPUS_LEAD,
    RoleType.DISTRICT_CAMPUS_LEAD,
    RoleType.IG_LEAD,
    RoleType.LEAD_ENABLER,
    RoleType.INTERN,
    RoleType.INTERN_LEAD,
    RoleType.DISCORD_MANAGER,
    RoleType.APPRAISER,
    RoleType.BOT_DEV,
    RoleType.COMIC_ADMIN,
    RoleType.SUSPEND,
]
SELF_SERVICE_ROLES = [
    RoleType.STUDENT,
    RoleType.MULEARNER,
    RoleType.MENTOR,
    RoleType.ENABLER,
    RoleType.COMPANY,
]

# In-memory "role table": every role, privileged ones included.
ROLE_TABLE = {f"id-{r.name.lower()}": Role(id=f"id-{r.name.lower()}", title=r.value) for r in RoleType}


class _AnyRoleQuerySet:
    """Looks up ANY role by id, like the old Role.objects.all() did."""

    def get(self, pk):
        try:
            return ROLE_TABLE[pk]
        except KeyError:
            raise Role.DoesNotExist from None


@pytest.fixture
def unrestricted_role_lookup():
    original = relations.PrimaryKeyRelatedField.get_queryset

    def get_queryset(field):
        if field.field_name == "role":
            return _AnyRoleQuerySet()
        return original(field)

    with mock.patch.object(relations.PrimaryKeyRelatedField, "get_queryset", get_queryset), \
            mock.patch("rest_framework.validators.UniqueValidator.__call__", return_value=None):
        yield


def signup(role):
    serializer = RegisterSerializer(data={
        "user": {
            "full_name": "Test User",
            "email": "test.user@example.com",
            "password": "a-strong-password",
            "role": f"id-{role.name.lower()}",
        }
    })
    return serializer, serializer.is_valid()


@pytest.mark.parametrize("role", PRIVILEGED_ROLES, ids=lambda r: r.name)
def test_C1_signup_cannot_request_privileged_role(unrestricted_role_lookup, role):
    with mock.patch.object(UserSerializer, "create") as create:
        serializer, valid = signup(role)
    assert not valid
    assert "role" in serializer.errors["user"]
    create.assert_not_called()


@pytest.mark.parametrize("role", SELF_SERVICE_ROLES, ids=lambda r: r.name)
def test_C1_signup_accepts_self_service_role(unrestricted_role_lookup, role):
    serializer, valid = signup(role)
    assert valid, serializer.errors
    assert serializer.validated_data["user"]["role"].title == role.value


def test_C1_signup_role_list_is_self_service_only():
    assert set(SIGNUP_ROLE_TITLES) == {r.value for r in SELF_SERVICE_ROLES}


def test_C1_signup_role_field_queryset_is_restricted():
    """First layer: the lookup itself only finds self-service roles."""
    field = UserSerializer().fields["role"]
    assert field.write_only
    assert not field.required
    lookup = field.queryset.query.where.children[0]
    assert lookup.lhs.target.name == "title"
    assert lookup.lookup_name == "in"
    assert set(lookup.rhs) == set(SIGNUP_ROLE_TITLES)
