"""GET /api/v1/dashboard/profile/user-profile/, as it behaves today (issue 0025's example route)."""

import uuid
from types import SimpleNamespace

import pytest
from rest_framework.test import APIClient

from tests.characterization.harness import mint_token

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]

URL = "/api/v1/dashboard/profile/user-profile/"


def test_a_signed_in_user_gets_their_profile(make_user, api_client, assert_envelope, golden):
    user = make_user(
        roles=["Student"], muid="profile-person@mulearn", full_name="Profile Person", email="profile-person@example.com"
    )

    response = api_client(user).get(URL)

    assert_envelope(response, has_error=False, status_code=200)
    golden(response, "profile_user_profile")


def test_without_a_token_the_profile_is_refused(golden):
    response = APIClient().get(URL)

    # Legacy auth failures answer HTTP 403 with statusCode 1000, and their body has no "response" key.
    assert response.status_code == 403
    golden(response, "profile_user_profile_no_token")


def test_with_an_expired_token_the_profile_is_refused(make_user, golden):
    user = make_user(roles=["Student"], muid="expired-person@mulearn")
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {mint_token(user, ['Student'], expires_in_seconds=-60)}")

    response = client.get(URL)

    # An expired token is refused like a missing one: HTTP 403, statusCode 1000, no "response" key.
    assert response.status_code == 403
    golden(response, "profile_user_profile_expired_token")


def test_a_token_for_a_user_that_no_longer_exists():
    gone = SimpleNamespace(id=uuid.uuid4(), muid="gone-person@mulearn")
    client = APIClient(raise_request_exception=False)
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {mint_token(gone, ['Student'])}")

    response = client.get(URL)

    # Today the view's User.objects.get() raises DoesNotExist, which nothing catches: a 500.
    # Pinned so a change to it is a decision, not an accident of the upgrade.
    assert response.status_code == 500
