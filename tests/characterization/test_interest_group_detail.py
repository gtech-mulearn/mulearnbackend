"""GET /api/v1/dashboard/ig/get/<id>/, as it behaves today (one of issue 0040's busy routes).

Admins and IG leads may load any interest group.
"""

import uuid

import pytest
from rest_framework.test import APIClient

from tests.characterization import factories

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]


def url(ig_id):
    return f"/api/v1/dashboard/ig/get/{ig_id}/"


@pytest.fixture
def interest_group():
    return factories.InterestGroupFactory(
        name="Detail IG", code="DTLIG", about="What this group does.", prerequisites="Curiosity."
    )


def test_an_admin_gets_the_interest_group(interest_group, make_user, api_client, assert_envelope, golden):
    admin = make_user(roles=["Admins"], muid="ig-admin@mulearn", full_name="IG Admin", email="ig-admin@example.com")

    response = api_client(admin).get(url(interest_group.id))

    assert_envelope(response, has_error=False, status_code=200)
    golden(response, "interest_group_detail")


def test_an_unknown_interest_group_is_not_found(make_user, api_client, golden):
    admin = make_user(roles=["Admins"], muid="ig-admin-missing@mulearn")

    response = api_client(admin).get(url(uuid.uuid4()))

    golden(response, "interest_group_detail_not_found")


def test_a_student_is_refused(interest_group, make_user, api_client, golden):
    student = make_user(roles=["Student"], muid="ig-student@mulearn")

    response = api_client(student).get(url(interest_group.id))

    golden(response, "interest_group_detail_student")


def test_without_a_token_the_interest_group_is_refused(interest_group, golden):
    response = APIClient().get(url(interest_group.id))

    assert response.status_code == 403
    golden(response, "interest_group_detail_no_token")
