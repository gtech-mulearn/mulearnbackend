"""GET /api/v1/dashboard/user/info/, as it behaves today: the harness end to end on the MySQL tier."""

import pytest
from django.db import OperationalError

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]

URL = "/api/v1/dashboard/user/info/"

# db.UserSettings has a preferred_mentor_tier column (backend 12d7b160, from dev) that the schema
# of record doesn't: its commit says "needs db-scripts alter-1.97", and no alter adds it yet, so the
# route's user_settings select fails on the vendored schema. strict=True turns this red as soon as
# the alter lands and is re-vendored; then delete the marker and rewrite the golden file with
# --update-golden.
MISSING_COLUMN = "user_settings.preferred_mentor_tier isn't in schema/latest.sql"


@pytest.mark.xfail(strict=True, raises=OperationalError, reason=MISSING_COLUMN)
def test_a_signed_in_user_gets_their_info(make_user, api_client, assert_envelope, golden, django_assert_num_queries):
    user = make_user(
        roles=["Student"], muid="info-person@mulearn", full_name="Info Person", email="info-person@example.com"
    )

    with django_assert_num_queries(7):
        response = api_client(user).get(URL)

    assert_envelope(response, has_error=False, status_code=200)
    golden(response, "dashboard_user_info")
