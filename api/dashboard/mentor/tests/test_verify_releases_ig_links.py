"""Approving a mentor application releases the IG links of the one it replaces.

Approval revokes the mentor's other APPROVED application of the same tier.
That application's MENTOR UserIgLink rows must be released for every tier,
not only IG_MENTOR: Company and Campus applications save IGs and get links for
them too. Before this fix, a Company/Campus application approved with no IGs
(an affiliation change whose IGs were all inactive, #3595) left the old links
active, so those IGs stayed in the mentor's task picker (Greptile on #3601).

No database: ORM calls are mocked. Covers:
  * the revoked application's IGs are released for every tier
  * IGs the approved application keeps are not released (no remove/re-add)
  * a revoked application without IGs releases nothing
  * release_mentor_ig_links keeps IGs another approved application claims
"""
import contextlib
from unittest import mock

import pytest

from api.dashboard.mentor import dash_mentor_helper as helper
from api.dashboard.mentor import serializers as mentor_serializers
from db.user import MentorApplication, User

IG = MentorApplication.MentorTier.IG_MENTOR.value
COMPANY = MentorApplication.MentorTier.COMPANY_MENTOR.value
CAMPUS = MentorApplication.MentorTier.CAMPUS_MENTOR.value
APPROVED = MentorApplication.Status.APPROVED

ADMIN = "admin-1"


def _application(app_id, tier, ig_ids):
    # org_id/org None: skips the company job-application and organization-link
    # steps, which this test is not about.
    return mock.Mock(
        id=app_id, mentor_tier=tier, preferred_ig_ids=ig_ids,
        org_id=None, org=None, user=mock.Mock(full_name="Mentor One"),
    )


def _approve(tier, ig_ids, revoked):
    """
    Approve an application of `tier` with `ig_ids` while `revoked` (other
    APPROVED applications of the same tier) are superseded.
    Returns the mocked release_mentor_ig_links and reconcile_mentor_ig_links.
    """
    instance = _application("app-new", tier, ig_ids)
    with mock.patch.object(mentor_serializers.MentorApplication, "objects") as applications, \
            mock.patch.object(mentor_serializers, "MentorScopeGrant") as grants, \
            mock.patch.object(mentor_serializers, "Role") as roles, \
            mock.patch.object(mentor_serializers, "UserRoleLink"), \
            mock.patch.object(mentor_serializers.transaction, "atomic", contextlib.nullcontext), \
            mock.patch.object(helper, "release_mentor_ig_links") as release, \
            mock.patch.object(helper, "reconcile_mentor_ig_links") as reconcile, \
            mock.patch.object(helper, "reconcile_mentor_ig_grants"), \
            mock.patch.object(helper, "notify_admins_company_mentor_decision"), \
            mock.patch.object(User, "every"), \
            mock.patch("db.mentor.SystemActionLog.objects"), \
            mock.patch("api.notification.notifications_utils.NotificationUtils.insert_notification"):
        applications.filter.return_value.exclude.return_value = revoked
        grants.objects.get_or_create.return_value = (mock.Mock(), True)
        roles.objects.filter.return_value.first.return_value = None
        mentor_serializers.MentorVerifySerializer(context={"user_id": ADMIN}).update(
            instance, {"status": APPROVED}
        )
    return release, reconcile


@pytest.mark.parametrize("tier", [COMPANY, CAMPUS])
def test_approval_without_igs_releases_the_old_applications_igs(tier):
    """The Greptile case: no IGs carried over, so no reconcile runs."""
    old = _application("app-old", tier, ["ig-1", "ig-2"])
    release, reconcile = _approve(tier, None, [old])
    release.assert_called_once_with(
        old.user, {"ig-1", "ig-2"}, exclude_application_id="app-old", actor_user_id=ADMIN
    )
    reconcile.assert_not_called()


@pytest.mark.parametrize("tier", [IG, COMPANY, CAMPUS])
def test_igs_the_new_application_keeps_are_not_released(tier):
    old = _application("app-old", tier, ["ig-1", "ig-2"])
    release, reconcile = _approve(tier, ["ig-1", "ig-3"], [old])
    release.assert_called_once_with(
        old.user, {"ig-2"}, exclude_application_id="app-old", actor_user_id=ADMIN
    )
    reconcile.assert_called_once()
    assert reconcile.call_args.args[1] == ["ig-1", "ig-3"]


@pytest.mark.parametrize("old_ig_ids", [None, []], ids=["none", "empty"])
def test_revoked_application_without_igs_releases_nothing(old_ig_ids):
    release, _ = _approve(COMPANY, None, [_application("app-old", COMPANY, old_ig_ids)])
    release.assert_not_called()


def test_nothing_is_released_when_the_new_application_keeps_every_ig():
    release, _ = _approve(IG, ["ig-1"], [_application("app-old", IG, ["ig-1"])])
    release.assert_not_called()


def test_every_superseded_application_is_released():
    first = _application("app-old-1", CAMPUS, ["ig-1"])
    second = _application("app-old-2", CAMPUS, ["ig-2"])
    release, _ = _approve(CAMPUS, None, [first, second])
    assert release.call_args_list == [
        mock.call(first.user, {"ig-1"}, exclude_application_id="app-old-1", actor_user_id=ADMIN),
        mock.call(second.user, {"ig-2"}, exclude_application_id="app-old-2", actor_user_id=ADMIN),
    ]


# ── release_mentor_ig_links: IGs another approved application claims stay ──

@pytest.mark.parametrize(
    "claimed, released",
    [(set(), {"ig-1", "ig-2"}), ({"ig-2"}, {"ig-1"}), ({"ig-1", "ig-2"}, set())],
    ids=["none-claimed", "one-claimed", "all-claimed"],
)
def test_release_keeps_igs_another_approved_application_claims(claimed, released):
    user = mock.Mock()
    with mock.patch.object(helper, "get_effective_ig_ids", return_value=claimed) as effective, \
            mock.patch.object(helper, "UserIgLink") as links:
        result = helper.release_mentor_ig_links(user, {"ig-1", "ig-2"}, "app-old", ADMIN)
    effective.assert_called_once_with(user, [], exclude_application_id="app-old")
    assert result == released
    if released:
        assert links.objects.filter.call_args.kwargs["ig_id__in"] == released
        links.objects.filter.return_value.update.assert_called_once()
    else:
        links.objects.filter.assert_not_called()
