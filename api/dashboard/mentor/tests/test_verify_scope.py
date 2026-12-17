"""Mentor approval checks the verifier against the application it decides.

PATCH /dashboard/mentor/verify/<id>/

The applicant can edit a pending application (tier, company, IGs) while it
waits. If the verifier's permission were checked on a copy read before the
row lock, an edit committed in between would make the approval grant a
company or IG that verifier was never checked against. These tests give the
view two versions of the application: the one a plain read sees (the
verifier's own scope) and the one the locked read sees (the applicant's
edit). Only the locked one may decide the outcome.

No database: the manager, helpers and serializer are mocked.
"""
import contextlib
from unittest import mock

import pytest

from api.dashboard.mentor import mentor_views
from db.organization import Organization
from db.user import MentorApplication, User
from utils.types import RoleType

VERIFIER = "verifier-1"
APPLICANT = "applicant-1"
S = MentorApplication.Status
IG = MentorApplication.MentorTier.IG_MENTOR.value
COMPANY = MentorApplication.MentorTier.COMPANY_MENTOR.value
CAMPUS = MentorApplication.MentorTier.CAMPUS_MENTOR.value

MY_ORG = Organization(id="org-mine", title="Tiny Startup")
OTHER_ORG = Organization(id="org-other", title="Big Company")


def application(*, tier=COMPANY, org=None, igs=None, status=S.PENDING, user=APPLICANT):
    return MentorApplication(
        id="app-1", user=User(id=user, full_name="Applicant", email="a@e.com"),
        mentor_tier=tier, status=status, org=org, preferred_ig_ids=igs or [],
        updated_by=User(id="admin-0", full_name="Earlier Admin", email="x@e.com"),
    )


def status_of(response):
    """CustomResponse puts the logical status (403 etc.) in the body."""
    return response.data["statusCode"]


@pytest.fixture
def view():
    """
    Run MentorVerifyAPI.patch with `before` as what a plain read returns and
    `locked` as what the locked read returns. Returns (response, serializer
    mock) so a test can see whether anything was saved.
    """
    def run(*, before, locked, admin=False, owns=(), leads=()):
        objects = mock.Mock()
        objects.select_related.return_value.filter.return_value.first.return_value = before
        objects.filter.return_value.first.return_value = before
        (objects.select_for_update.return_value
         .select_related.return_value
         .filter.return_value
         .first.return_value) = locked

        def is_owner(actor_id, app):
            return actor_id == VERIFIER and app.mentor_tier == COMPANY and app.org_id in owns

        def is_ig_lead(actor_id, app):
            ig_ids = set(app.preferred_ig_ids or [])
            return actor_id == VERIFIER and app.mentor_tier == IG and bool(ig_ids) and ig_ids <= set(leads)

        serializer = mock.Mock()
        serializer.is_valid.return_value = True
        serializer.validated_data = {"status": S.APPROVED}
        serializer.data = {}
        request = mock.Mock()
        request.data = {"status": S.APPROVED}

        with mock.patch.object(mentor_views.MentorApplication, "objects", objects), \
                mock.patch.object(mentor_views.JWTUtils, "fetch_user_id", return_value=VERIFIER), \
                mock.patch.object(mentor_views.JWTUtils, "fetch_role", return_value=[RoleType.ADMIN.value] if admin else []), \
                mock.patch.object(mentor_views, "_is_company_owner_of", side_effect=is_owner), \
                mock.patch.object(mentor_views, "_is_ig_lead_of", side_effect=is_ig_lead), \
                mock.patch.object(mentor_views.transaction, "atomic", contextlib.nullcontext), \
                mock.patch.object(mentor_views.serializers, "MentorVerifySerializer", return_value=serializer), \
                mock.patch("db.company.Company.objects") as companies, \
                mock.patch("api.notification.service.NotificationService.dispatch"):
            # Both test companies have a verified owner, so an admin may not
            # step in for them.
            companies.filter.return_value.exists.return_value = True
            companies.filter.return_value.first.return_value = None
            response = mentor_views.MentorVerifyAPI().patch(request, "app-1")
        return response, serializer

    return run


# ── the race: scope changed between the plain read and the lock ─────────────

def test_company_owner_cannot_approve_an_application_moved_to_another_company(view):
    response, serializer = view(
        before=application(org=MY_ORG),
        locked=application(org=OTHER_ORG),
        owns={MY_ORG.id},
    )
    assert status_of(response) == 403
    serializer.save.assert_not_called()


def test_ig_lead_cannot_approve_an_application_moved_to_another_ig(view):
    response, serializer = view(
        before=application(tier=IG, igs=["ig-web"]),
        locked=application(tier=IG, igs=["ig-ai"]),
        leads={"ig-web"},
    )
    assert status_of(response) == 403
    serializer.save.assert_not_called()


def test_ig_lead_cannot_approve_once_an_ig_they_dont_lead_is_added(view):
    response, serializer = view(
        before=application(tier=IG, igs=["ig-web"]),
        locked=application(tier=IG, igs=["ig-web", "ig-ai"]),
        leads={"ig-web"},
    )
    assert status_of(response) == 403
    serializer.save.assert_not_called()


def test_company_owner_cannot_approve_once_the_tier_changes_to_ig(view):
    response, serializer = view(
        before=application(org=MY_ORG),
        locked=application(tier=IG, igs=["ig-ai"]),
        owns={MY_ORG.id},
    )
    assert status_of(response) == 403
    serializer.save.assert_not_called()


def test_admin_cannot_step_in_once_the_application_moves_to_a_company_with_an_owner(view):
    # The company the admin saw had no verified owner, so the admin could
    # decide; the edited one has an owner, who is the sole verifier.
    response, serializer = view(
        before=application(org=None),
        locked=application(org=OTHER_ORG),
        admin=True,
    )
    assert status_of(response) == 403
    serializer.save.assert_not_called()


# ── the verifier's scope is judged on the locked row ────────────────────────

def test_owner_of_the_locked_company_can_approve(view):
    # Even if a stale read pointed elsewhere, the locked row decides.
    response, serializer = view(
        before=application(org=OTHER_ORG),
        locked=application(org=MY_ORG),
        owns={MY_ORG.id},
    )
    assert status_of(response) == 200
    serializer.save.assert_called_once()


def test_ig_lead_of_every_locked_ig_can_approve(view):
    response, serializer = view(
        before=application(tier=IG, igs=["ig-web"]),
        locked=application(tier=IG, igs=["ig-web", "ig-ai"]),
        leads={"ig-web", "ig-ai"},
    )
    assert status_of(response) == 200
    serializer.save.assert_called_once()


def test_admin_can_approve_an_ig_application(view):
    response, serializer = view(
        before=application(tier=IG, igs=["ig-web"]),
        locked=application(tier=IG, igs=["ig-ai"]),
        admin=True,
    )
    assert status_of(response) == 200
    serializer.save.assert_called_once()


def test_only_an_admin_can_decide_a_campus_mentor_application(view):
    response, serializer = view(
        before=application(tier=CAMPUS),
        locked=application(tier=CAMPUS),
        owns={MY_ORG.id},
        leads={"ig-web"},
    )
    assert status_of(response) == 403
    serializer.save.assert_not_called()

    response, serializer = view(
        before=application(tier=CAMPUS),
        locked=application(tier=CAMPUS),
        admin=True,
    )
    assert status_of(response) == 200
    serializer.save.assert_called_once()


# ── other checks also run on the locked row ─────────────────────────────────

def test_missing_application_is_404(view):
    response, serializer = view(before=None, locked=None, admin=True)
    assert status_of(response) == 404
    serializer.save.assert_not_called()


def test_application_deleted_before_the_lock_is_404_not_500(view):
    response, serializer = view(before=application(org=MY_ORG), locked=None, owns={MY_ORG.id})
    assert status_of(response) == 404
    serializer.save.assert_not_called()


def test_cannot_verify_own_application(view):
    response, serializer = view(
        before=application(tier=IG, igs=["ig-web"], user=VERIFIER),
        locked=application(tier=IG, igs=["ig-web"], user=VERIFIER),
        admin=True,
    )
    assert status_of(response) == 403
    serializer.save.assert_not_called()


@pytest.mark.parametrize("decided", [S.APPROVED, S.REJECTED])
def test_already_decided_application_is_refused(view, decided):
    response, serializer = view(
        before=application(tier=IG, igs=["ig-web"]),
        locked=application(tier=IG, igs=["ig-web"], status=decided),
        admin=True,
    )
    assert status_of(response) == 400
    serializer.save.assert_not_called()
