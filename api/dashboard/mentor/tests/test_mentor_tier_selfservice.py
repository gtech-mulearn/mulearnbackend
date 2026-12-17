"""Mentor application uses the signup mentor type; Campus Mentor is not self-service.

No database: ORM calls are mocked. Covers:
  * POST /mentor/register/ falls back to user_settings.preferred_mentor_tier
  * the applicant can't apply for, switch to, or resubmit a self-applied
    CAMPUS_MENTOR application
  * Campus Lead / admin created (nominated) Campus applications stay editable
  * the admin paths still accept CAMPUS_MENTOR
"""
from unittest import mock

import pytest
from django.http import QueryDict
from rest_framework.exceptions import ValidationError

from api.dashboard.mentor import mentor_views
from api.dashboard.mentor import serializers as mentor_serializers
from api.dashboard.mentor.serializers import (
    CAMPUS_MENTOR_SELF_SERVICE_ERROR,
    IG_UNAVAILABLE_ERROR,
    AdminAssignMentorSerializer,
    MentorIgPreferenceSerializer,
    MentorRegisterSerializer,
    MentorUpdateSerializer,
    is_nominated_application,
)
from api.dashboard.roles.dash_roles_serializer import UserRoleCreateSerializer
from db.organization import Organization
from db.user import MentorApplication, Role, User
from utils.types import RoleType

IG = MentorApplication.MentorTier.IG_MENTOR.value
COMPANY = MentorApplication.MentorTier.COMPANY_MENTOR.value
CAMPUS = MentorApplication.MentorTier.CAMPUS_MENTOR.value

APPLICANT = "user-1"
LEAD = "lead-1"


# ── MentorRegisterSerializer ────────────────────────────────────────────────

def test_register_serializer_refuses_campus():
    serializer = MentorRegisterSerializer(data={"mentor_tier": CAMPUS})
    assert not serializer.is_valid()
    assert serializer.errors["mentor_tier"] == [CAMPUS_MENTOR_SELF_SERVICE_ERROR]


@pytest.mark.parametrize("tier", [IG, COMPANY])
def test_register_serializer_keeps_ig_and_company(tier):
    assert MentorRegisterSerializer().validate_mentor_tier(tier) == tier


def test_register_serializer_ig_application_is_valid():
    with mock.patch.object(mentor_serializers, "_active_ig_ids", return_value={"ig-1"}):
        serializer = MentorRegisterSerializer(data={"mentor_tier": IG, "preferred_ig_ids": ["ig-1"]})
        assert serializer.is_valid(), serializer.errors


@pytest.mark.parametrize(
    "serializer_class", [MentorRegisterSerializer, MentorUpdateSerializer, MentorIgPreferenceSerializer]
)
def test_unavailable_ig_is_refused(serializer_class):
    """Inactive and unknown IGs both miss the active lookup."""
    with mock.patch.object(mentor_serializers, "_active_ig_ids", return_value={"ig-1"}):
        with pytest.raises(ValidationError) as error:
            serializer_class().validate_preferred_ig_ids(["ig-1", "ig-old"])
    assert error.value.detail == [IG_UNAVAILABLE_ERROR]


def test_ig_lookup_only_counts_active_igs():
    with mock.patch.object(mentor_serializers, "InterestGroup") as ig_model:
        ig_model.objects.filter.return_value.values_list.return_value = ["IG-1"]
        assert mentor_serializers._active_ig_ids(["ig-1", "ig-old"]) == {"ig-1"}
    ig_model.objects.filter.assert_called_once_with(id__in=["ig-1", "ig-old"], status="active")


def _admin_assign_errors(tier, ig_ids):
    with mock.patch.object(User, "objects") as users, \
            mock.patch.object(Organization, "objects"), \
            mock.patch.object(mentor_serializers, "_active_ig_ids", return_value={"ig-1"}):
        users.filter.return_value = []
        with pytest.raises(ValidationError) as error:
            AdminAssignMentorSerializer().validate(
                {"user_muids": [], "mentor_tier": tier, "org_id": "org-1", "ig_ids": ig_ids}
            )
    return error.value.detail


def _role_assign_errors(tier, ig_ids):
    with mock.patch.object(Role, "objects") as roles, \
            mock.patch.object(Organization, "objects"), \
            mock.patch.object(mentor_serializers, "_active_ig_ids", return_value={"ig-1"}):
        roles.filter.return_value.first.return_value = mock.Mock(title=RoleType.MENTOR.value)
        with pytest.raises(ValidationError) as error:
            UserRoleCreateSerializer().validate(
                {"role": {"id": "role-1"}, "mentor_tier": tier, "org_id": "org-1", "ig_ids": ig_ids}
            )
    return error.value.detail


@pytest.mark.parametrize("assign_errors", [_admin_assign_errors, _role_assign_errors])
@pytest.mark.parametrize("tier", [IG, COMPANY, CAMPUS])
def test_admin_cannot_assign_an_unavailable_ig_for_any_tier(assign_errors, tier):
    errors = assign_errors(tier, ["ig-1", "ig-old"])
    assert list(errors) == ["ig_ids"]
    assert str(errors["ig_ids"]).endswith("invalid or not active: ig-old")


@pytest.mark.parametrize("assign_errors", [_admin_assign_errors, _role_assign_errors])
def test_admin_must_still_pick_an_ig_for_an_ig_mentor(assign_errors):
    assert "required" in str(assign_errors(IG, [])["ig_ids"])


# ── MentorUpdateSerializer (PATCH /mentor/register/) ────────────────────────

def _application(tier, created_by, status=MentorApplication.Status.REJECTED):
    applicant = User(id=APPLICANT, full_name="A", email="a@example.com")
    college = Organization(id="org-1", title="College", org_type="College")
    return MentorApplication(
        id="app-1", user=applicant, mentor_tier=tier, status=status,
        org=college if tier == CAMPUS else None,
        created_by_id=created_by, updated_by_id=created_by,
    )


def _update(instance, data):
    serializer = MentorUpdateSerializer(instance, data=data, partial=True, context={"user_id": APPLICANT})
    return serializer, serializer.is_valid()


@pytest.mark.parametrize("from_tier", [IG, COMPANY])
def test_update_cannot_switch_to_campus(from_tier):
    serializer, valid = _update(_application(from_tier, APPLICANT), {"mentor_tier": CAMPUS})
    assert not valid
    assert serializer.errors["mentor_tier"] == [CAMPUS_MENTOR_SELF_SERVICE_ERROR]


@pytest.mark.parametrize("data", [{"reason": "please"}, {"mentor_tier": CAMPUS}], ids=["tier-omitted", "tier-sent"])
def test_update_cannot_resubmit_a_self_applied_campus_application(data):
    """An old self-applied Campus application (from before this fix) stays refused."""
    serializer, valid = _update(_application(CAMPUS, APPLICANT), data)
    assert not valid
    assert serializer.errors["mentor_tier"] == [CAMPUS_MENTOR_SELF_SERVICE_ERROR]


@pytest.mark.parametrize("created_by", [LEAD, "admin-1"], ids=["campus-lead", "admin"])
@pytest.mark.parametrize(
    "status", [MentorApplication.Status.REJECTED, MentorApplication.Status.PENDING,
               MentorApplication.Status.GRANT_REVOKED],
)
def test_nominated_campus_application_stays_editable(created_by, status):
    # A REJECTED one is a resubmit, which runs the duplicate check: no duplicate here.
    with mock.patch.object(mentor_serializers.MentorApplication, "objects") as objects:
        objects.filter.return_value.exclude.return_value.filter.return_value.exists.return_value = False
        serializer, valid = _update(_application(CAMPUS, created_by, status), {"reason": "updated"})
    assert valid, serializer.errors


def test_nominated_campus_application_can_resend_its_tier():
    instance = _application(CAMPUS, LEAD)
    with mock.patch.object(mentor_serializers.MentorApplication, "objects") as objects:
        objects.filter.return_value.exclude.return_value.filter.return_value.exists.return_value = False
        serializer, valid = _update(instance, {"mentor_tier": CAMPUS})
    assert valid, serializer.errors


def test_nominated_campus_application_may_move_to_ig():
    """Leaving Campus is not self-registering as Campus: unchanged behaviour."""
    instance = _application(CAMPUS, LEAD)
    with mock.patch.object(mentor_serializers.MentorApplication, "objects") as objects:
        objects.filter.return_value.exclude.return_value.exists.return_value = False
        serializer, valid = _update(instance, {"mentor_tier": IG, "org": None})
    assert valid, serializer.errors


def test_is_nominated_application():
    assert is_nominated_application(_application(CAMPUS, LEAD))
    assert not is_nominated_application(_application(CAMPUS, APPLICANT))


# ── MentorRegistrationAPI.post: fallback to the signup preference ───────────

class _Captured(Exception):
    pass


def _post(body, preferred=None, duplicate=False):
    """
    Run MentorRegistrationAPI.post with the ORM mocked. The serializer is
    replaced by one that records the data it was given, unless the request
    stops earlier (duplicate check).
    """
    captured = {}

    class RecordingSerializer:
        def __init__(self, data, context):
            captured["data"] = data
            captured["context"] = context

        def is_valid(self):
            raise _Captured

    request = mock.Mock()
    request.data = body
    with mock.patch.object(mentor_views.JWTUtils, "fetch_user_id", return_value=APPLICANT), \
            mock.patch.object(mentor_views, "UserSettings") as user_settings, \
            mock.patch.object(mentor_views.MentorApplication, "objects") as applications, \
            mock.patch.object(mentor_views.serializers, "MentorRegisterSerializer", RecordingSerializer):
        user_settings.objects.filter.return_value.values_list.return_value.first.return_value = preferred
        applications.filter.return_value.exists.return_value = duplicate
        try:
            response = mentor_views.MentorRegistrationAPI().post(request)
        except _Captured:
            response = None
    return response, captured, user_settings, applications


@pytest.mark.parametrize("missing", [{}, {"mentor_tier": None}, {"mentor_tier": ""}], ids=["missing", "null", "blank"])
@pytest.mark.parametrize("preferred", [IG, COMPANY])
def test_missing_tier_is_filled_from_signup_preference(missing, preferred):
    body = {"preferred_ig_ids": ["ig-1"], "org": "org-1", **missing}
    _, captured, user_settings, _ = _post(body, preferred=preferred)
    assert captured["data"]["mentor_tier"] == preferred
    user_settings.objects.filter.assert_called_once_with(user_id=APPLICANT)


def test_sent_tier_wins_over_preference_and_preference_is_not_read():
    _, captured, user_settings, _ = _post({"mentor_tier": IG}, preferred=COMPANY)
    assert captured["data"]["mentor_tier"] == IG
    user_settings.objects.filter.assert_not_called()


@pytest.mark.parametrize("preferred", [None, CAMPUS, "MENTOR", "garbage"])
def test_no_usable_preference_leaves_tier_missing(preferred):
    """Serializer then gives today's 'required' error (see the real-serializer test)."""
    _, captured, _, _ = _post({"preferred_ig_ids": ["ig-1"]}, preferred=preferred)
    assert not captured["data"].get("mentor_tier")


def test_without_preference_the_real_serializer_still_says_required():
    request = mock.Mock()
    request.data = {}
    with mock.patch.object(mentor_views.JWTUtils, "fetch_user_id", return_value=APPLICANT), \
            mock.patch.object(mentor_views, "UserSettings") as user_settings:
        user_settings.objects.filter.return_value.values_list.return_value.first.return_value = None
        response = mentor_views.MentorRegistrationAPI().post(request)
    assert response.status_code == 400
    assert response.data["message"]["mentor_tier"] == ["This field is required."]


def test_duplicate_check_uses_the_filled_in_tier():
    response, captured, _, applications = _post({"preferred_ig_ids": ["ig-1"]}, preferred=IG, duplicate=True)
    assert "data" not in captured  # stopped before the serializer
    assert response.status_code == 400
    assert response.data["message"]["general"] == ["You already have an active or pending IG mentor application."]
    applications.filter.assert_called_once()
    assert applications.filter.call_args.kwargs["mentor_tier"] == IG


def test_company_preference_without_org_gets_the_org_error():
    response, captured, _, _ = _post({"preferred_ig_ids": ["ig-1"]}, preferred=COMPANY)
    assert "data" not in captured
    assert response.data["message"]["general"] == ["Organization is required for this mentor tier."]


def test_campus_tier_reaches_the_serializer_refusal():
    """Campus is no longer special-cased in the view; the serializer refuses it."""
    request = mock.Mock()
    request.data = {"mentor_tier": CAMPUS, "org": "org-1"}
    with mock.patch.object(mentor_views.JWTUtils, "fetch_user_id", return_value=APPLICANT), \
            mock.patch.object(mentor_views.MentorApplication, "objects") as applications, \
            mock.patch("rest_framework.relations.PrimaryKeyRelatedField.to_internal_value", return_value=None):
        response = mentor_views.MentorRegistrationAPI().post(request)
    applications.filter.assert_not_called()
    assert response.status_code == 400
    assert response.data["message"]["mentor_tier"] == [CAMPUS_MENTOR_SELF_SERVICE_ERROR]


def test_querydict_body_is_copied_not_mutated():
    body = QueryDict("preferred_ig_ids=ig-1", mutable=False)
    _, captured, _, _ = _post(body, preferred=IG)
    assert captured["data"]["mentor_tier"] == IG
    assert "mentor_tier" not in body


def test_json_body_is_not_mutated():
    body = {"preferred_ig_ids": ["ig-1"]}
    _post(body, preferred=IG)
    assert "mentor_tier" not in body


# ── Admin paths still accept Campus Mentor ──────────────────────────────────

def test_admin_assign_still_accepts_campus():
    assert AdminAssignMentorSerializer().fields["mentor_tier"].to_internal_value(CAMPUS) == CAMPUS


def test_role_assignment_still_accepts_campus():
    assert UserRoleCreateSerializer().fields["mentor_tier"].to_internal_value(CAMPUS) == CAMPUS


def test_admin_role_assignment_never_writes_user_settings():
    """The preference is the user's signup choice; admin assignment leaves it alone."""
    import inspect

    from api.dashboard.mentor import serializers as ms
    from api.dashboard.roles import dash_roles_serializer as rs

    assert "preferred_mentor_tier" not in inspect.getsource(rs.UserRoleCreateSerializer)
    assert "preferred_mentor_tier" not in inspect.getsource(ms.AdminAssignMentorSerializer)
