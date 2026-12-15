"""POST /api/v1/register/, as it behaves today (one of issue 0040's busy routes).

The auth service and the welcome email are replaced: only this backend's answer is pinned.
"""

from unittest import mock

import pytest
from rest_framework.test import APIClient

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]

URL = "/api/v1/register/"


@pytest.fixture(autouse=True)
def outside_services():
    tokens = {"accessToken": "access-token-from-auth", "refreshToken": "refresh-token-from-auth"}
    with (
        mock.patch("api.register.register_views.get_auth_token", return_value=tokens) as get_auth_token,
        mock.patch("api.register.register_views.safe_enqueue") as safe_enqueue,
    ):
        yield get_auth_token, safe_enqueue


def body(**user):
    return {
        "user": {"full_name": "Signup Person", "email": "signup-person@example.com", "password": "a-strong-password"}
        | user
    }


def test_a_new_person_signs_up(outside_services, assert_envelope, golden):
    response = APIClient().post(URL, body(), format="json")

    assert_envelope(response, has_error=False, status_code=200)
    golden(response, "signup")
    get_auth_token, safe_enqueue = outside_services
    assert get_auth_token.call_args.args[1] == "a-strong-password"
    assert safe_enqueue.call_count == 1


def test_an_invalid_email_is_refused(golden):
    response = APIClient().post(URL, body(email="not-an-email"), format="json")

    golden(response, "signup_invalid_email")


def test_an_unknown_field_is_refused(golden):
    response = APIClient().post(URL, body() | {"nickname": "sig"}, format="json")

    golden(response, "signup_unknown_field")


def test_an_email_already_used_is_refused(make_user, golden):
    make_user(muid="signup-taken@mulearn", email="signup-person@example.com")

    response = APIClient().post(URL, body(), format="json")

    golden(response, "signup_email_taken")


def test_a_signup_without_a_password_is_refused(golden):
    user = body()["user"]
    del user["password"]

    response = APIClient().post(URL, {"user": user}, format="json")

    golden(response, "signup_no_password")
