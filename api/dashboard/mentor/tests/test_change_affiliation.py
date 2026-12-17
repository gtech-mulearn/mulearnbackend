"""Changing affiliation carries over only active Interest Groups.

POST /dashboard/mentor/change-company/ (MentorChangeCompanyAPI) copies the IGs
of the mentor's latest approved application into the new PENDING application.
No database: ORM calls are mocked. Covers:
  * inactive IGs are dropped and active ones kept, in their saved spelling
  * an IG mentor with no active IG left is refused and nothing is created
  * a Company or Campus mentor whose saved IGs are all inactive still gets an
    application, with no IGs
"""
from unittest import mock

import pytest

from api.dashboard.mentor import mentor_views
from db.user import MentorApplication, User

IG = MentorApplication.MentorTier.IG_MENTOR.value
COMPANY = MentorApplication.MentorTier.COMPANY_MENTOR.value
CAMPUS = MentorApplication.MentorTier.CAMPUS_MENTOR.value

MENTOR = "mentor-1"
NO_ACTIVE_IG_ERROR = (
    "None of your Interest Groups are active. Update your Interest Groups "
    "before changing your affiliation."
)


def _change_affiliation(tier, saved_ig_ids, active_ig_ids):
    """
    Run MentorChangeCompanyAPI.post (past the Mentor role check) for a mentor
    whose latest approved application has `tier` and `saved_ig_ids`, when only
    `active_ig_ids` (lower-cased) are active IGs.
    Returns the response and the mocked MentorApplication manager.
    """
    request = mock.Mock()
    request.data = {"org_id": "org-new", "reason": "moved"}
    latest = mock.Mock(id="app-old", mentor_tier=tier, preferred_ig_ids=saved_ig_ids, org=None)
    new_org = mock.Mock(id="org-new", title="New Org")

    with mock.patch.object(mentor_views.JWTUtils, "fetch_user_id", return_value=MENTOR), \
            mock.patch.object(mentor_views, "Organization") as organizations, \
            mock.patch.object(mentor_views.MentorApplication, "objects") as applications, \
            mock.patch.object(mentor_views, "UserMentor") as user_mentors, \
            mock.patch.object(mentor_views.serializers, "_active_ig_ids", return_value=set(active_ig_ids)), \
            mock.patch.object(mentor_views.serializers, "MentorRegisterSerializer") as app_serializer, \
            mock.patch.object(User, "every"), \
            mock.patch("db.user.UserRoleLink.objects"), \
            mock.patch("db.company.Company.objects"), \
            mock.patch("db.mentor.SystemActionLog.objects"), \
            mock.patch("api.notification.notifications_utils.NotificationUtils.insert_notification"):
        organizations.objects.filter.return_value.first.return_value = new_org
        applications.filter.return_value.order_by.return_value.first.return_value = latest
        applications.filter.return_value.exists.return_value = False
        user_mentors.objects.filter.return_value.first.return_value = mock.Mock()
        app_serializer.return_value.data = {}
        response = mentor_views.MentorChangeCompanyAPI.post.__wrapped__(
            mentor_views.MentorChangeCompanyAPI(), request
        )
    return response, applications


def _created_ig_ids(applications):
    applications.create.assert_called_once()
    return applications.create.call_args.kwargs["preferred_ig_ids"]


@pytest.mark.parametrize("tier", [IG, COMPANY, CAMPUS])
def test_inactive_igs_are_dropped_and_active_ones_kept(tier):
    response, applications = _change_affiliation(
        tier, saved_ig_ids=["ig-1", "ig-old", "ig-2"], active_ig_ids={"ig-1", "ig-2"}
    )
    assert response.status_code == 200
    assert _created_ig_ids(applications) == ["ig-1", "ig-2"]


def test_carried_igs_keep_their_saved_spelling():
    """The active lookup returns lower-cased ids; the saved ids are kept as saved."""
    response, applications = _change_affiliation(
        IG, saved_ig_ids=["IG-1", "ig-old"], active_ig_ids={"ig-1"}
    )
    assert response.status_code == 200
    assert _created_ig_ids(applications) == ["IG-1"]


@pytest.mark.parametrize("saved_ig_ids", [["ig-old", "ig-gone"], [], None], ids=["all-inactive", "empty", "none"])
def test_ig_mentor_with_no_active_ig_is_refused(saved_ig_ids):
    """Approving it would revoke the mentor's old IG grants and add none."""
    response, applications = _change_affiliation(IG, saved_ig_ids=saved_ig_ids, active_ig_ids=set())
    assert response.status_code == 400
    assert response.data["message"]["general"] == [NO_ACTIVE_IG_ERROR]
    applications.create.assert_not_called()


@pytest.mark.parametrize("tier", [COMPANY, CAMPUS])
@pytest.mark.parametrize("saved_ig_ids", [["ig-old", "ig-gone"], None], ids=["all-inactive", "none"])
def test_company_and_campus_mentors_without_active_igs_still_apply(tier, saved_ig_ids):
    """Only IG mentors need IGs; the others get an application with none."""
    response, applications = _change_affiliation(tier, saved_ig_ids=saved_ig_ids, active_ig_ids=set())
    assert response.status_code == 200
    assert _created_ig_ids(applications) is None
