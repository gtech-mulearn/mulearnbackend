"""Exercise the mobile edit-profile flow against isolated unmanaged tables."""
from unittest.mock import patch

import pytest
from django.db import connections
from django.db.utils import ConnectionHandler
from django.utils.timezone import now
from rest_framework.test import APIRequestFactory, force_authenticate

from api.dashboard.college.college_view import CollegeChangeAPI
from api.dashboard.profile.profile_view import UserProfileEditView
from db.organization import (
    Country, Department, District, Organization, OrgAffiliation, State,
    UserOrganizationLink, Zone,
)
from db.user import User
from utils.permission import JWTUtils


@pytest.fixture
def learner(django_db_blocker):
    local = ConnectionHandler({"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}})
    db = local["default"]
    previous = connections["default"]
    connections["default"] = db
    try:
        with django_db_blocker.unblock():
            with db.schema_editor() as editor:
                for model in (User, Country, State, Zone, District, OrgAffiliation, Organization,
                              Department, UserOrganizationLink):
                    editor.create_model(model)
            user = User.objects.create(id="anu", muid="anu@mulearn", full_name="Anu", email="anu@example.org")
            audit = {"created_by": user, "updated_by": user}
            country = Country.objects.create(name="India", **audit)
            state = State.objects.create(name="Kerala", country=country, **audit)
            zone = Zone.objects.create(name="Central", state=state, **audit)
            district = District.objects.create(name="Ernakulam", zone=zone, **audit)
            for code, kind in (("A", "College"), ("B", "College"), ("C", "Community")):
                Organization.objects.create(id=code, code=code, title=code, org_type=kind, district=district, **audit)
            UserOrganizationLink.objects.create(user=user, org_id="C", verified=True, created_by=user)
            with patch.object(JWTUtils, "fetch_user_id", return_value=user.id):
                yield user
    finally:
        connections["default"] = previous
        local.close_all()


def change(user, org="A", **data):
    request = APIRequestFactory().patch("/", {"org_id": org, **data}, format="json")
    force_authenticate(request, user=user)
    return CollegeChangeAPI.as_view()(request)


def profile(user):
    request = APIRequestFactory().get("/")
    force_authenticate(request, user=user)
    return UserProfileEditView.as_view()(request).data["response"]


def test_round_trip_and_transfer(learner):
    assert profile(learner)["graduation_year"] is None
    assert change(learner, graduation_year=2000).status_code == 200
    link = UserOrganizationLink.objects.get(user=learner, org_id="A")
    assert (link.graduation_year, link.is_alumni) == ("2000", True)
    assert profile(learner)["graduation_year"] == "2000"

    assert change(learner, "B").status_code == 200
    link.refresh_from_db()
    assert (link.org_id, link.graduation_year, link.is_alumni) == ("B", "2000", True)
    for year in (str(now().year), "2040"):
        assert change(learner, "B", graduation_year=year).status_code == 200
        link.refresh_from_db()
        assert (link.graduation_year, link.is_alumni) == (year, False)
        assert profile(learner)["graduation_year"] == year

    community = UserOrganizationLink.objects.get(user=learner, org_id="C")
    assert (community.graduation_year, community.is_alumni) == (None, False)


def test_optional_year_and_invalid_transfer(learner):
    assert change(learner).status_code == 200
    link = UserOrganizationLink.objects.get(user=learner, org_id="A")
    assert (link.graduation_year, link.is_alumni) == (None, False)
    for invalid in (1999, 2041, "20XX", "02024", "", None, 2024.5):
        response = change(learner, "B", graduation_year=invalid)
        assert response.status_code == 400
        assert "graduation_year" in response.data["message"]
    link.refresh_from_db()
    assert (link.org_id, link.graduation_year) == ("A", None)


def test_profile_uses_newest_college_link(learner):
    for org, year in (("A", "2020"), ("B", "2030")):
        UserOrganizationLink.objects.create(user=learner, org_id=org, verified=True,
                                            created_by=learner, graduation_year=year)
    assert profile(learner)["graduation_year"] == "2030"
