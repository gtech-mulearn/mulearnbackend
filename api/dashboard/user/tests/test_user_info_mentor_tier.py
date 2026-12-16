"""GET /dashboard/user/info/ returns preferred_mentor_tier (no database)."""
from unittest import mock

import pytest

from api.dashboard.user import dash_user_views
from api.dashboard.user.dash_user_serializer import UserSerializer
from db.user import User, UserSettings


def _user_with_settings(tier):
    user = User(id="user-1", muid="u@mulearn", full_name="U", email="u@example.com")
    # Building the forward side caches the reverse one-to-one, so
    # user.user_settings_user returns this row without a query.
    UserSettings(user=user, preferred_mentor_tier=tier)
    return user


@pytest.mark.parametrize("tier", ["IG_MENTOR", "COMPANY_MENTOR", None])
def test_returns_the_stored_tier(tier):
    assert UserSerializer().get_preferred_mentor_tier(_user_with_settings(tier)) == tier


def test_missing_settings_row_returns_none_instead_of_crashing():
    """Older accounts may have no user_settings row."""

    class NoSettingsUser:
        @property
        def user_settings_user(self):
            raise UserSettings.DoesNotExist

    assert UserSerializer().get_preferred_mentor_tier(NoSettingsUser()) is None


def test_field_is_in_the_response_fields():
    assert "preferred_mentor_tier" in UserSerializer.Meta.fields
    assert UserSerializer().fields["preferred_mentor_tier"].read_only


def test_user_info_loads_settings_in_the_same_query():
    """select_related keeps the new field from adding a query per request."""
    with mock.patch.object(dash_user_views.JWTUtils, "fetch_muid", return_value="u@mulearn"), \
            mock.patch.object(dash_user_views.User, "objects") as objects, \
            mock.patch.object(dash_user_views.dash_user_serializer, "UserSerializer") as serializer:
        serializer.return_value.data = {"preferred_mentor_tier": "IG_MENTOR"}
        response = dash_user_views.UserInfoAPI().get(mock.Mock())

    objects.select_related.assert_called_once_with("user_settings_user")
    assert response.data["response"]["preferred_mentor_tier"] == "IG_MENTOR"
