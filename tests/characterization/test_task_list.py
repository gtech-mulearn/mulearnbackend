"""GET /api/v1/dashboard/task/list/, as it behaves today (one of issue 0040's busy routes).

Optional authentication: no token reads the public list, a bad token is refused.
"""

import pytest
from rest_framework.test import APIClient

from tests.characterization import factories
from tests.characterization.harness import mint_token

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]

URL = "/api/v1/dashboard/task/list/"


@pytest.fixture
def tasks():
    task_type = factories.TaskTypeFactory(title="General")
    factories.TaskListFactory(
        hashtag="#characterization-open", title="Open Task", karma=40, type=task_type, description="Anyone can do this."
    )
    ig = factories.InterestGroupFactory(name="Task List IG", code="TLIG")
    factories.TaskListFactory(hashtag="#characterization-ig", title="IG Task", karma=60, type=task_type, ig=ig)
    return ig


def test_without_a_token_the_public_list_is_returned(tasks, assert_envelope, golden):
    response = APIClient().get(URL)

    assert_envelope(response, has_error=False, status_code=200)
    golden(response, "task_list_anonymous")


def test_a_signed_in_student_gets_the_list(tasks, make_user, api_client, assert_envelope, golden):
    user = make_user(
        roles=["Student"], muid="task-reader@mulearn", full_name="Task Reader", email="task-reader@example.com"
    )

    response = api_client(user).get(URL)

    assert_envelope(response, has_error=False, status_code=200)
    golden(response, "task_list_student")


def test_an_interest_group_can_be_previewed(tasks, assert_envelope, golden):
    response = APIClient().get(URL, {"ig_id": tasks.id})

    assert_envelope(response, has_error=False, status_code=200)
    golden(response, "task_list_ig_preview")


def test_an_unknown_interest_group_preview(tasks, golden):
    response = APIClient().get(URL, {"ig_id": "no-such-ig"})

    golden(response, "task_list_unknown_ig")


def test_with_an_expired_token_the_list_is_refused(tasks, make_user, golden):
    user = make_user(roles=["Student"], muid="task-expired@mulearn")
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {mint_token(user, ['Student'], expires_in_seconds=-60)}")

    response = client.get(URL)

    # A token that is sent must be valid: HTTP 403, statusCode 1000, no "response" key.
    assert response.status_code == 403
    golden(response, "task_list_expired_token")
