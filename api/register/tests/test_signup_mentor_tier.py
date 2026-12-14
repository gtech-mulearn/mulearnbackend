"""Signup mentor type (user.preferred_mentor_tier).

A mentor picks IG Mentor or Company Mentor at signup. The choice is stored on
user_settings so the mentor application can reuse it. Campus Mentor is never
self-chosen (a Campus Lead nominates), and only a Mentor signup may send it.

No database: the role lookup and the email uniqueness check are stubbed like
test_signup_roles.py does, and create() runs against mocked ORM calls.
"""
from unittest import mock

import pytest

from api.register import serializers as register_serializers
from api.register.serializers import (
    CAMPUS_MENTOR_SELF_SERVICE_ERROR,
    RegisterSerializer,
    UserSerializer,
    fill_missing_preferred_mentor_tier,
)
from db.user import Role, User
from utils.types import RoleType

from .test_signup_roles import unrestricted_role_lookup  # noqa: F401  (fixture)

MENTOR = RoleType.MENTOR
NON_MENTOR_SIGNUP_ROLES = [RoleType.STUDENT, RoleType.ENABLER, RoleType.COMPANY, RoleType.MULEARNER]

_MISSING = object()


def signup(role=None, tier=_MISSING):
    user = {
        "full_name": "Test User",
        "email": "test.user@example.com",
        "password": "a-strong-password",
    }
    if role is not None:
        user["role"] = f"id-{role.name.lower()}"
    if tier is not _MISSING:
        user["preferred_mentor_tier"] = tier
    serializer = RegisterSerializer(data={"user": user})
    return serializer, serializer.is_valid()


def user_errors(serializer):
    return serializer.errors.get("user", {})


# ── Accepted ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("tier", ["IG_MENTOR", "COMPANY_MENTOR"])
def test_mentor_signup_accepts_ig_and_company(unrestricted_role_lookup, tier):
    serializer, valid = signup(MENTOR, tier)
    assert valid, serializer.errors
    assert serializer.validated_data["user"]["preferred_mentor_tier"] == tier


@pytest.mark.parametrize("tier", [_MISSING, None, ""], ids=["missing", "null", "blank"])
def test_mentor_signup_without_tier_is_still_valid(unrestricted_role_lookup, tier):
    """Old clients that don't send the field keep working; null/"" mean 'not chosen'."""
    serializer, valid = signup(MENTOR, tier)
    assert valid, serializer.errors
    assert serializer.validated_data["user"].get("preferred_mentor_tier") is None


@pytest.mark.parametrize("role", NON_MENTOR_SIGNUP_ROLES, ids=lambda r: r.name)
@pytest.mark.parametrize("tier", [None, ""], ids=["null", "blank"])
def test_non_mentor_signup_with_empty_tier_is_valid(unrestricted_role_lookup, role, tier):
    serializer, valid = signup(role, tier)
    assert valid, serializer.errors


# ── Refused ─────────────────────────────────────────────────────────────────

def test_mentor_signup_refuses_campus_mentor(unrestricted_role_lookup):
    serializer, valid = signup(MENTOR, "CAMPUS_MENTOR")
    assert not valid
    assert user_errors(serializer)["preferred_mentor_tier"] == [CAMPUS_MENTOR_SELF_SERVICE_ERROR]


@pytest.mark.parametrize(
    "tier", ["MENTOR", "ig_mentor", "IG Mentor", "Company Mentor", "ADMIN", "x" * 40]
)
def test_mentor_signup_refuses_anything_but_the_exact_values(unrestricted_role_lookup, tier):
    serializer, valid = signup(MENTOR, tier)
    assert not valid
    assert "preferred_mentor_tier" in user_errors(serializer)


@pytest.mark.parametrize("role", NON_MENTOR_SIGNUP_ROLES, ids=lambda r: r.name)
@pytest.mark.parametrize("tier", ["IG_MENTOR", "COMPANY_MENTOR"])
def test_non_mentor_signup_cannot_send_a_tier(unrestricted_role_lookup, role, tier):
    serializer, valid = signup(role, tier)
    assert not valid
    assert user_errors(serializer)["preferred_mentor_tier"] == ["Only mentors can choose a mentor type."]


def test_signup_without_role_cannot_send_a_tier(unrestricted_role_lookup):
    """No role means the Mulearner default, so a tier is refused."""
    serializer, valid = signup(None, "IG_MENTOR")
    assert not valid
    assert "preferred_mentor_tier" in user_errors(serializer)


def test_refused_signup_cannot_be_saved(unrestricted_role_lookup):
    with mock.patch.object(UserSerializer, "create") as create:
        serializer, valid = signup(MENTOR, "CAMPUS_MENTOR")
        assert not valid
        with pytest.raises(AssertionError):
            serializer.save()  # DRF refuses save() on invalid data
    create.assert_not_called()


def test_field_is_write_only_and_optional():
    field = UserSerializer().fields["preferred_mentor_tier"]
    assert field.write_only
    assert not field.required


# ── create(): the value lands on user_settings ──────────────────────────────

@pytest.fixture
def mocked_create_orm():
    """Mock every ORM call UserSerializer.create makes (no database)."""
    user = User(id="user-1", full_name="Test User", email="t@example.com", muid="test-user@mulearn")
    with mock.patch.object(register_serializers.register_helper, "generate_muid", return_value=user.muid), \
            mock.patch("rest_framework.serializers.ModelSerializer.create", return_value=user), \
            mock.patch.object(register_serializers, "Wallet"), \
            mock.patch.object(register_serializers, "Socials"), \
            mock.patch.object(register_serializers, "UserSettings") as user_settings, \
            mock.patch.object(register_serializers, "Level") as level, \
            mock.patch.object(register_serializers, "UserRoleLink"), \
            mock.patch.object(register_serializers, "UserIgLink"):
        level.objects.filter.return_value.first.return_value = None
        yield user, user_settings


def _validated_user(tier=_MISSING):
    data = {
        "full_name": "Test User",
        "email": "t@example.com",
        "password": "pw",
        "role": Role(id="id-mentor", title=RoleType.MENTOR.value),
    }
    if tier is not _MISSING:
        data["preferred_mentor_tier"] = tier
    return data


@pytest.mark.parametrize("tier", ["IG_MENTOR", "COMPANY_MENTOR"])
def test_create_stores_tier_on_user_settings(mocked_create_orm, tier):
    user, user_settings = mocked_create_orm
    UserSerializer().create(_validated_user(tier))
    user_settings.objects.create.assert_called_once()
    assert user_settings.objects.create.call_args.kwargs["preferred_mentor_tier"] == tier
    assert user_settings.objects.create.call_args.kwargs["user"] is user


@pytest.mark.parametrize("tier", [_MISSING, None, ""], ids=["missing", "null", "blank"])
def test_create_stores_null_when_no_tier(mocked_create_orm, tier):
    _, user_settings = mocked_create_orm
    UserSerializer().create(_validated_user(tier))
    assert user_settings.objects.create.call_args.kwargs["preferred_mentor_tier"] is None


def test_create_never_passes_tier_to_the_user_row(mocked_create_orm):
    """preferred_mentor_tier is not a User column: it must be popped first."""
    with mock.patch("rest_framework.serializers.ModelSerializer.create") as model_create:
        model_create.return_value = User(id="user-1", full_name="T", email="t@example.com")
        UserSerializer().create(_validated_user("IG_MENTOR"))
    assert "preferred_mentor_tier" not in model_create.call_args.args[-1]


# ── Google retry for an orphan user (serializer skipped) ────────────────────

@pytest.fixture
def orphan_orm():
    with mock.patch.object(register_serializers, "UserRoleLink") as role_link, \
            mock.patch.object(register_serializers, "UserSettings") as user_settings:
        yield role_link, user_settings


def test_fill_missing_sets_tier_for_a_mentor_with_none(orphan_orm):
    role_link, user_settings = orphan_orm
    role_link.objects.filter.return_value.exists.return_value = True
    user_settings.objects.filter.return_value.update.return_value = 1
    user = User(id="user-1")

    assert fill_missing_preferred_mentor_tier(user, "IG_MENTOR") is True
    # Only rows with no stored value are touched: never overwrite.
    user_settings.objects.filter.assert_called_once_with(user=user, preferred_mentor_tier__isnull=True)
    user_settings.objects.filter.return_value.update.assert_called_once_with(preferred_mentor_tier="IG_MENTOR")
    role_link.objects.filter.assert_called_once_with(user=user, role__title=RoleType.MENTOR.value)


def test_fill_missing_keeps_an_existing_value(orphan_orm):
    role_link, user_settings = orphan_orm
    role_link.objects.filter.return_value.exists.return_value = True
    user_settings.objects.filter.return_value.update.return_value = 0  # already set
    assert fill_missing_preferred_mentor_tier(User(id="user-1"), "COMPANY_MENTOR") is False


@pytest.mark.parametrize("tier", [None, "", "CAMPUS_MENTOR", "MENTOR", "ig_mentor"])
def test_fill_missing_ignores_invalid_tiers(orphan_orm, tier):
    role_link, user_settings = orphan_orm
    assert fill_missing_preferred_mentor_tier(User(id="user-1"), tier) is False
    user_settings.objects.filter.assert_not_called()


def test_fill_missing_ignores_non_mentors(orphan_orm):
    role_link, user_settings = orphan_orm
    role_link.objects.filter.return_value.exists.return_value = False
    assert fill_missing_preferred_mentor_tier(User(id="user-1"), "IG_MENTOR") is False
    user_settings.objects.filter.assert_not_called()


@pytest.mark.parametrize("tier", ["IG_MENTOR", None])
def test_google_orphan_retry_passes_the_sent_tier_on(tier):
    """The orphan re-issue path skips the serializer, so it must hand the tier over."""
    from rest_framework.test import APIRequestFactory

    from api.register import register_views

    orphan = User(id="orphan-1", email="g@example.com", password=None, full_name="G")
    user_payload = {"full_name": "G"}
    if tier:
        user_payload["preferred_mentor_tier"] = tier
    request = APIRequestFactory().post(
        "/api/v1/register/", {"tempToken": "t", "user": user_payload}, format="json"
    )
    with mock.patch.object(register_views, "verify_google_temp_token",
                           return_value={"email": "g@example.com", "fullName": "G"}), \
            mock.patch.object(register_views.User, "every") as every, \
            mock.patch.object(register_views, "get_auth_token_by_id", return_value={}), \
            mock.patch.object(register_serializers, "UserDetailSerializer") as detail, \
            mock.patch.object(register_serializers, "fill_missing_preferred_mentor_tier") as fill:
        every.filter.return_value.first.return_value = orphan
        detail.return_value.data = {}
        response = register_views.RegisterDataAPI.as_view()(request)

    assert response.status_code == 200, response.data
    fill.assert_called_once_with(orphan, tier)
