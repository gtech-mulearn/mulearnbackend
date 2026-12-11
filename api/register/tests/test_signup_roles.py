"""Security audit C1: signup must not accept privileged roles.

These tests check the serializer's rules only and never touch the database.
"""
from unittest import mock

import pytest
from rest_framework import serializers as drf_serializers

from api.register.serializers import SIGNUP_ROLE_TITLES, UserSerializer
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


def test_C1_signup_role_list_is_self_service_only():
    assert set(SIGNUP_ROLE_TITLES) == {
        RoleType.STUDENT.value,
        RoleType.MULEARNER.value,
        RoleType.MENTOR.value,
        RoleType.ENABLER.value,
        RoleType.COMPANY.value,
    }
    for role in PRIVILEGED_ROLES:
        assert role.value not in SIGNUP_ROLE_TITLES


def test_C1_signup_role_field_queryset_is_restricted():
    field = UserSerializer().fields["role"]
    assert field.write_only
    assert not field.required
    # The queryset is filtered to the allow-list (checked on the SQL, no DB call).
    where = field.get_queryset().query.where
    lookup = where.children[0]
    assert lookup.lhs.target.name == "title"
    assert lookup.lookup_name == "in"
    assert set(lookup.rhs) == set(SIGNUP_ROLE_TITLES)


def test_C1_signup_cannot_request_admin():
    """An id outside the allow-list (e.g. Admin's) fails validation with a 400."""
    field = UserSerializer().fields["role"]
    restricted_qs = mock.Mock()
    restricted_qs.get.side_effect = Role.DoesNotExist
    with mock.patch.object(field, "get_queryset", return_value=restricted_qs):
        with pytest.raises(drf_serializers.ValidationError) as exc:
            field.to_internal_value("admin-role-id")
    assert exc.value.get_codes() == ["does_not_exist"]
    restricted_qs.get.assert_called_once_with(pk="admin-role-id")
