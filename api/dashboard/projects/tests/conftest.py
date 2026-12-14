from datetime import timedelta

import jwt
import pytest
from django.conf import settings
from rest_framework.test import APIClient
from db.user import User
from db.projects import Project
from utils.utils import DateTimeUtils


def _bearer(user_id):
    # The views read the user id from the JWT header (JWTUtils.fetch_user_id),
    # so force_authenticate alone is not enough.
    expiry = (DateTimeUtils.get_current_utc_time() + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S%z")
    token = jwt.encode({"id": user_id, "expiry": expiry, "roles": []}, settings.SECRET_KEY, algorithm="HS256")
    return f"Bearer {token}"


@pytest.fixture
def user_fixture(db):
    return User.objects.create(id="u-owner-1", muid="MU-OWNER", full_name="Owner User", email="owner@test.com")


@pytest.fixture
def other_user_fixture(db):
    return User.objects.create(id="u-other-1", muid="MU-OTHER", full_name="Other User", email="other@test.com")


@pytest.fixture
def auth_client(user_fixture):
    client = APIClient()
    client.force_authenticate(user=user_fixture)
    client.credentials(HTTP_AUTHORIZATION=_bearer(user_fixture.id))
    return client


@pytest.fixture
def other_auth_client(other_user_fixture):
    client = APIClient()
    client.force_authenticate(user=other_user_fixture)
    client.credentials(HTTP_AUTHORIZATION=_bearer(other_user_fixture.id))
    return client


@pytest.fixture
def project_fixture(user_fixture):
    return Project.objects.create(
        id="5b0c9a2e-0d1f-4c3a-8e7b-000000000001", title="Demo", description="d",
        status="published", created_by=user_fixture, updated_by=user_fixture,
    )


@pytest.fixture
def skill_fixture(user_fixture):
    from db.skill import Skill
    return Skill.objects.create(id="sk-1", name="Python", code="PY",
                                created_by=user_fixture, updated_by=user_fixture)
