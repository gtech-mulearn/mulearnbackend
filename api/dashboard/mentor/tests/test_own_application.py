"""The applicant can see and edit their own mentor application until it is decided.

GET  /dashboard/mentor/register/   own application with every form field
PATCH /dashboard/mentor/register/  edit while PENDING, resubmit while REJECTED

No database: MentorApplication.objects is replaced by a small in-memory
queryset so the selection rules actually run; other ORM calls are mocked.
"""
import contextlib
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

from api.dashboard.mentor import mentor_views
from api.dashboard.mentor import serializers as mentor_serializers
from api.dashboard.mentor.serializers import MentorUpdateSerializer
from db.organization import Organization
from db.user import MentorApplication, User, UserMentor

ME = "user-1"
OTHER = "user-2"
S = MentorApplication.Status
IG = MentorApplication.MentorTier.IG_MENTOR.value
COMPANY = MentorApplication.MentorTier.COMPANY_MENTOR.value

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


def app(id, status, *, user=ME, tier=IG, days=0, org=None, note=None, expires=None, created_by=None):
    return MentorApplication(
        id=id, user=User(id=user, full_name="U", email=f"{user}@e.com"), mentor_tier=tier, status=status,
        org=org, reason=f"reason {id}", preferred_ig_ids=["ig-1"], verification_note=note,
        nomination_expires_at=expires, created_by_id=created_by or user, updated_by_id=user,
        created_at=T0 + timedelta(days=days), updated_at=T0 + timedelta(days=days),
    )


class FakeQS:
    """
    Enough of a QuerySet for these views and the update serializer's
    duplicate check: filter / exclude / order_by / first / exists.
    """

    def __init__(self, rows, calls=None):
        self.rows = list(rows)
        self.calls = calls if calls is not None else []

    def _clone(self, rows):
        return FakeQS(rows, self.calls)

    @staticmethod
    def _match(row, key, value):
        if key == "user_id":
            return row.user_id == value
        if key == "user":
            return row.user_id == value.id
        if key == "status__in":
            return row.status in value
        if key == "org":
            return row.org_id == (value.id if value is not None else None)
        if key == "pk":
            return row.pk == value
        return getattr(row, key) == value

    def filter(self, **kw):
        self.calls.append(("filter", kw))
        return self._clone([r for r in self.rows if all(self._match(r, k, v) for k, v in kw.items())])

    def exclude(self, **kw):
        return self._clone([r for r in self.rows if not all(self._match(r, k, v) for k, v in kw.items())])

    def select_related(self, *a):
        return self

    def select_for_update(self):
        self.calls.append(("select_for_update", {}))
        return self

    def order_by(self, *keys):
        rows = list(self.rows)
        for key in reversed(keys):
            rows.sort(key=lambda r: getattr(r, key.lstrip("-")), reverse=key.startswith("-"))
        return self._clone(rows)

    def first(self):
        return self.rows[0] if self.rows else None

    def exists(self):
        return bool(self.rows)


def status_of(response):
    """CustomResponse puts the logical status (404 etc.) in the body."""
    return response.data["statusCode"]


@pytest.fixture
def orm():
    """Patch the ORM the views touch; yields a setter for the application rows."""
    state = {"calls": []}
    profile = UserMentor(id="um-1", about="About me " * 10, expertise="Python, Django, SQL", hours="2-5")
    socials = mock.Mock(linkedin="https://www.linkedin.com/in/me")

    # mentor_views.MentorApplication is the same class the serializers use,
    # so one fake manager serves the views and the duplicate check.
    with mock.patch.object(mentor_views.JWTUtils, "fetch_user_id", return_value=ME), \
            mock.patch.object(mentor_views.MentorApplication, "objects") as objects, \
            mock.patch.object(mentor_views, "Socials") as socials_model, \
            mock.patch.object(mentor_views, "InterestGroup") as ig_model, \
            mock.patch.object(mentor_serializers, "get_user_mentor_profile", return_value=profile), \
            mock.patch.object(mentor_views.transaction, "atomic", contextlib.nullcontext), \
            mock.patch("rest_framework.validators.UniqueValidator.__call__", return_value=None):
        socials_model.objects.filter.return_value.first.return_value = socials
        ig_model.objects.filter.return_value.values.return_value = []
        state["igs"] = ig_model.objects.filter

        def set_rows(*rows):
            qs = FakeQS(rows, state["calls"])
            objects.filter.side_effect = qs.filter
            objects.select_for_update.side_effect = qs.select_for_update
        state["set_rows"] = set_rows
        yield state


def get(query=None):
    request = mock.Mock()
    request.query_params = query or {}
    return mentor_views.MentorRegistrationAPI().get(request)


# ── GET: which application is shown ─────────────────────────────────────────

def test_get_returns_the_pending_application_with_every_form_field(orm):
    company = Organization(id="org-9", title="Acme Corp", org_type="Company")
    orm["set_rows"](app("a1", S.PENDING, tier=COMPANY, org=company))
    response = get()
    assert status_of(response) == 200
    data = response.data["response"]
    assert data["id"] == "a1"
    assert data["status"] == S.PENDING
    assert data["editable"] is True
    assert data["mentor_tier"] == COMPANY
    assert data["org"] == "org-9"
    assert data["company"] == "Acme Corp"
    assert data["reason"] == "reason a1"
    assert data["preferred_ig_ids"] == ["ig-1"]
    assert data["about"].startswith("About me")
    assert data["expertise"] == "Python, Django, SQL"
    assert data["hours"] == "2-5"
    assert data["linkedin"] == "https://www.linkedin.com/in/me"
    assert data["rejection_reason"] is None


def test_get_names_saved_igs_whatever_their_status(orm):
    """The IG list only has active IGs, so the form needs the rest from here."""
    old_ig = {"id": "ig-1", "name": "Old IG", "status": "inactive"}
    orm["igs"].return_value.values.return_value = [old_ig]
    orm["set_rows"](app("a1", S.PENDING))
    data = get().data["response"]
    assert data["preferred_igs"] == [old_ig]
    assert data["preferred_ig_ids"] == ["ig-1"]
    orm["igs"].assert_called_once_with(id__in=["ig-1"])


def test_get_leaves_out_deleted_igs(orm):
    orm["set_rows"](app("a1", S.PENDING))
    data = get().data["response"]
    assert data["preferred_igs"] == []
    assert data["preferred_ig_ids"] == ["ig-1"]


def test_get_prefers_pending_over_a_newer_rejection(orm):
    orm["set_rows"](app("p", S.PENDING, days=1), app("r", S.REJECTED, tier=COMPANY, days=5))
    assert get().data["response"]["id"] == "p"


def test_get_returns_the_newest_pending_when_there_are_several(orm):
    orm["set_rows"](app("old", S.PENDING, days=1), app("new", S.PENDING, tier=COMPANY, days=3))
    assert get().data["response"]["id"] == "new"


def test_get_shows_an_approved_mentors_pending_change_request(orm):
    orm["set_rows"](app("ok", S.APPROVED, days=1), app("change", S.PENDING, days=2))
    assert get().data["response"]["id"] == "change"


def test_get_shows_a_rejection_with_its_reason(orm):
    orm["set_rows"](app("r", S.REJECTED, note="Add more detail"))
    data = get().data["response"]
    assert data["id"] == "r"
    assert data["editable"] is True
    assert data["rejection_reason"] == "Add more detail"


def test_get_ignores_an_old_rejection_followed_by_a_newer_application(orm):
    """Rejected, then applied again and got approved: nothing to show by default."""
    orm["set_rows"](app("r", S.REJECTED, days=1), app("ok", S.APPROVED, days=4))
    assert status_of(get()) == 404


@pytest.mark.parametrize("rows", [(), (app("ok", S.APPROVED),), (app("rv", S.GRANT_REVOKED),)],
                         ids=["none", "approved-only", "revoked-only"])
def test_get_404_when_nothing_is_waiting_or_rejected(orm, rows):
    orm["set_rows"](*rows)
    response = get()
    assert status_of(response) == 404
    assert response.data["message"]["general"] == ["No mentor application found for your account."]


def test_get_never_returns_someone_elses_application(orm):
    orm["set_rows"](app("theirs", S.PENDING, user=OTHER))
    assert status_of(get()) == 404
    assert status_of(get({"id": "theirs"})) == 404


def test_get_unknown_id_is_404(orm):
    orm["set_rows"](app("mine", S.PENDING))
    assert status_of(get({"id": "nope"})) == 404


def test_get_blank_id_means_default_selection(orm):
    orm["set_rows"](app("mine", S.PENDING))
    assert get({"id": ""}).data["response"]["id"] == "mine"


@pytest.mark.parametrize("status,editable", [
    (S.PENDING, True), (S.REJECTED, True), (S.APPROVED, False), (S.GRANT_REVOKED, False),
])
def test_get_by_id_returns_any_own_application_with_editable_flag(orm, status, editable):
    orm["set_rows"](app("x", status))
    data = get({"id": "x"}).data["response"]
    assert data["id"] == "x"
    assert data["status"] == status
    assert data["editable"] is editable


def test_get_without_socials_or_org_still_works(orm):
    orm["set_rows"](app("a1", S.PENDING))
    with mock.patch.object(mentor_views, "Socials") as socials_model:
        socials_model.objects.filter.return_value.first.return_value = None
        data = get().data["response"]
    assert data["linkedin"] is None
    assert data["company"] is None
    assert data["org"] is None


def test_get_without_a_mentor_profile_row_returns_empty_profile_fields(orm):
    orm["set_rows"](app("a1", S.PENDING))
    with mock.patch.object(mentor_serializers, "get_user_mentor_profile", return_value=None):
        data = get().data["response"]
    assert data["about"] is None and data["expertise"] is None and data["hours"] is None


def test_get_does_not_need_the_mentor_role():
    """A new applicant's Mentor role is unverified; GET must not be role-gated."""
    assert not hasattr(mentor_views.MentorRegistrationAPI.get, "__wrapped__")


# ── PATCH: who may edit, and safely ─────────────────────────────────────────

def patch(body):
    request = mock.Mock()
    request.data = body
    return mentor_views.MentorRegistrationAPI().patch(request)


@pytest.fixture
def saved():
    """Capture what MentorUpdateSerializer.save() is asked to write."""
    with mock.patch.object(MentorUpdateSerializer, "save", autospec=True) as save:
        def fake_save(self, **kwargs):
            for key, value in kwargs.items():
                setattr(self.instance, key, value)
            return self.instance
        save.side_effect = fake_save
        yield save


def test_patch_needs_an_id(orm, saved):
    orm["set_rows"](app("a1", S.PENDING))
    response = patch({"reason": "x"})
    assert status_of(response) == 400
    assert response.data["message"]["general"] == ["Mentor application ID ('id') is required for an update."]
    saved.assert_not_called()


def test_patch_locks_the_row_and_returns_the_full_application(orm, saved):
    orm["set_rows"](app("a1", S.PENDING))
    response = patch({"id": "a1", "reason": "better reason"})
    assert status_of(response) == 200, response.data
    assert orm["calls"][0] == ("select_for_update", {})  # locked before anything else
    data = response.data["response"]
    assert data["status"] == S.PENDING
    assert data["editable"] is True
    assert data["linkedin"] == "https://www.linkedin.com/in/me"
    assert response.data["message"]["general"] == ["Mentor application updated successfully."]


def test_patch_refuses_an_approved_application(orm, saved):
    orm["set_rows"](app("a1", S.APPROVED))
    response = patch({"id": "a1", "reason": "x"})
    assert status_of(response) == 400
    assert "already approved" in response.data["message"]["general"][0]
    saved.assert_not_called()


def test_patch_refuses_a_revoked_application(orm, saved):
    orm["set_rows"](app("a1", S.GRANT_REVOKED))
    response = patch({"id": "a1", "reason": "x"})
    assert status_of(response) == 400
    assert response.data["message"]["general"] == [
        "This mentor application can no longer be edited. Please submit a new application."
    ]
    saved.assert_not_called()


def test_patch_cannot_touch_someone_elses_application(orm, saved):
    orm["set_rows"](app("theirs", S.PENDING, user=OTHER))
    assert status_of(patch({"id": "theirs", "reason": "x"})) == 404
    saved.assert_not_called()


def test_patch_resubmits_a_rejection_as_pending(orm, saved):
    orm["set_rows"](app("r", S.REJECTED, note="no"))
    response = patch({"id": "r", "reason": "fixed"})
    assert status_of(response) == 200, response.data
    kwargs = saved.call_args.kwargs
    assert kwargs["status"] == S.PENDING
    assert kwargs["verification_note"] is None
    assert "nomination_expires_at" not in kwargs
    data = response.data["response"]
    assert data["status"] == S.PENDING and data["rejection_reason"] is None
    assert response.data["message"]["general"] == ["Mentor registration updated and resubmitted successfully."]


def test_resubmitting_an_expired_nomination_restarts_its_clock(orm, saved):
    expired = T0 - timedelta(days=30)
    orm["set_rows"](app("n", S.REJECTED, expires=expired, created_by="lead-1"))
    response = patch({"id": "n", "reason": "ready now"})
    assert status_of(response) == 200, response.data
    new_expiry = saved.call_args.kwargs["nomination_expires_at"]
    assert new_expiry > datetime.now(timezone.utc) + timedelta(days=13)


def test_editing_a_pending_nomination_keeps_its_expiry(orm, saved):
    """Only a resubmit restarts the clock; editing while pending doesn't extend it."""
    expires = datetime.now(timezone.utc) + timedelta(days=3)
    orm["set_rows"](app("n", S.PENDING, expires=expires, created_by="lead-1"))
    assert status_of(patch({"id": "n", "reason": "edit"})) == 200
    assert "nomination_expires_at" not in saved.call_args.kwargs


def test_patch_validation_errors_save_nothing(orm, saved):
    orm["set_rows"](app("a1", S.PENDING))
    response = patch({"id": "a1", "linkedin": "not-a-linkedin-url"})
    assert status_of(response) == 400
    assert "linkedin" in response.data["message"]
    saved.assert_not_called()


# ── Resubmitting must not create a second pending application ──────────────

def test_resubmit_refused_when_the_same_tier_is_already_pending(orm, saved):
    orm["set_rows"](app("r", S.REJECTED, days=1), app("p", S.PENDING, days=2))
    response = patch({"id": "r", "reason": "again"})
    assert status_of(response) == 400
    assert "already have a pending IG mentor application" in str(response.data["message"])
    saved.assert_not_called()


# A pending application next to an approval of its tier is a change request
# (MentorPreferredIgAPI / MentorChangeCompanyAPI). Approving it supersedes the
# old approval, so the approval must never block editing or resubmitting it.

def test_rejected_ig_change_request_can_be_resubmitted(orm, saved):
    orm["set_rows"](
        app("ok", S.APPROVED, days=1),
        app("change", S.REJECTED, days=2, note="pick fewer IGs"),
    )
    with mock.patch.object(mentor_serializers, "_active_ig_ids", return_value={"ig-2"}):
        response = patch({"id": "change", "preferred_ig_ids": ["ig-2"]})
    assert status_of(response) == 200, response.data
    assert saved.call_args.kwargs["status"] == S.PENDING


def test_rejected_company_ig_change_request_can_be_resubmitted(orm, saved):
    """An IG change on a Company mentor keeps the same company: same tier, same org."""
    acme = Organization(id="org-a", title="Acme", org_type="Company")
    orm["set_rows"](
        app("ok", S.APPROVED, tier=COMPANY, org=acme, days=1),
        app("change", S.REJECTED, tier=COMPANY, org=acme, days=2),
    )
    assert status_of(patch({"id": "change", "reason": "again"})) == 200


def test_rejected_company_change_request_can_be_resubmitted(orm, saved):
    acme = Organization(id="org-a", title="Acme", org_type="Company")
    globex = Organization(id="org-g", title="Globex", org_type="Company")
    orm["set_rows"](
        app("ok", S.APPROVED, tier=COMPANY, org=acme, days=1),
        app("move", S.REJECTED, tier=COMPANY, org=globex, days=2),
    )
    assert status_of(patch({"id": "move", "reason": "again"})) == 200


def test_pending_change_request_can_be_edited_with_its_tier_in_the_body(orm, saved):
    """The old check counted the approval whenever mentor_tier was sent."""
    orm["set_rows"](app("ok", S.APPROVED, days=1), app("change", S.PENDING, days=2))
    assert status_of(patch({"id": "change", "mentor_tier": IG, "reason": "edit"})) == 200


def test_change_request_still_blocked_by_another_pending_one(orm, saved):
    orm["set_rows"](
        app("ok", S.APPROVED, days=1),
        app("change", S.REJECTED, days=2),
        app("other", S.PENDING, days=3),
    )
    assert status_of(patch({"id": "change", "reason": "again"})) == 400
    saved.assert_not_called()


def test_resubmit_allowed_when_only_another_rejection_exists(orm, saved):
    orm["set_rows"](app("r", S.REJECTED, days=1), app("r2", S.REJECTED, days=2))
    assert status_of(patch({"id": "r", "reason": "again"})) == 200


def test_company_resubmit_checks_the_same_company_only(orm, saved):
    acme = Organization(id="org-a", title="Acme", org_type="Company")
    globex = Organization(id="org-g", title="Globex", org_type="Company")
    orm["set_rows"](
        app("r", S.REJECTED, tier=COMPANY, org=acme, days=1),
        app("g", S.PENDING, tier=COMPANY, org=globex, days=2),
    )
    assert status_of(patch({"id": "r", "reason": "again"})) == 200

    orm["set_rows"](
        app("r", S.REJECTED, tier=COMPANY, org=acme, days=1),
        app("a", S.PENDING, tier=COMPANY, org=acme, days=2),
    )
    assert status_of(patch({"id": "r", "reason": "again"})) == 400


def test_editing_a_pending_application_without_tier_or_org_skips_the_duplicate_query(orm, saved):
    orm["set_rows"](app("p", S.PENDING), app("other", S.PENDING))
    assert status_of(patch({"id": "p", "reason": "edit"})) == 200
    dup_queries = [kw for name, kw in orm["calls"] if name == "filter" and "status__in" in kw]
    assert dup_queries == []
