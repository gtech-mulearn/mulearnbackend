"""A revoked mentor application releases its IG links, whatever its tier.

Approval links every tier's preferred_ig_ids as MENTOR UserIgLink rows, not
only IG_MENTOR ones. The paths that revoke an application released those
links only for IG_MENTOR, so a Company or Campus application's IGs stayed in
the mentor's task picker after it was revoked. Greptile found the approval
case on #3601: a Company/Campus application approved with no IGs (an
affiliation change whose IGs were all inactive, #3595) left the old links
active. Admin revoke and Mentor role removal had the same tier check.

No database: ORM calls are mocked. Covers:
  * approval releases the replaced application's IGs for every tier, except
    the IGs the approved application keeps (no remove/re-add)
  * a revoked application without IGs releases nothing
  * admin revoke (DELETE /mentor/admin/assign/<muid>/) and Mentor role
    removal (DELETE /roles/user-role/) release every tier's IGs
  * release_mentor_ig_links keeps IGs another approved application claims
"""
import contextlib
from unittest import mock

import pytest

from api.dashboard.mentor import dash_mentor_helper as helper
from api.dashboard.mentor import mentor_views
from api.dashboard.mentor import serializers as mentor_serializers
from api.dashboard.roles import dash_roles_views
from db.user import MentorApplication, MentorScopeGrant, Role, User, UserRoleLink
from utils.types import RoleType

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


# ── Admin revoke and Mentor role removal ───────────────────────────────────

def _approved_queryset(apps):
    """Stands in for MentorApplication.objects.filter(...): iterable, chainable."""
    qs = mock.MagicMock()
    qs.__iter__.side_effect = lambda: iter(apps)
    qs.filter.return_value = qs
    qs.exists.return_value = True
    return qs


def _admin_revoke(apps):
    user = mock.Mock()
    request = mock.Mock(query_params={})
    with mock.patch.object(mentor_views.JWTUtils, "fetch_user_id", return_value=ADMIN), \
            mock.patch.object(User, "objects") as users, \
            mock.patch.object(mentor_views, "UserMentor"), \
            mock.patch.object(mentor_views.MentorApplication, "objects") as applications, \
            mock.patch.object(MentorScopeGrant, "objects"), \
            mock.patch.object(Role, "objects"), \
            mock.patch.object(UserRoleLink, "objects"), \
            mock.patch("django.db.transaction.atomic", contextlib.nullcontext), \
            mock.patch.object(helper, "release_mentor_ig_links") as release:
        users.filter.return_value.first.return_value = user
        applications.filter.return_value = _approved_queryset(apps)
        response = mentor_views.AdminAssignMentorAPI.delete.__wrapped__(
            mentor_views.AdminAssignMentorAPI(), request, "muid-1"
        )
    assert response.status_code == 200
    return user, release


def _remove_mentor_role(apps):
    user = mock.Mock(id="mentor-1")
    link = mock.Mock(id="link-1", user=user, role=mock.Mock(title=RoleType.MENTOR.value))
    request = mock.Mock(data={"user_id": "mentor-1", "role_id": "role-mentor"})
    with mock.patch.object(dash_roles_views.UserRoleLink, "objects") as role_links, \
            mock.patch.object(dash_roles_views, "includes_caller", return_value=False), \
            mock.patch.object(dash_roles_views.JWTUtils, "fetch_user_id", return_value=ADMIN), \
            mock.patch.object(dash_roles_views.transaction, "atomic", contextlib.nullcontext), \
            mock.patch.object(MentorApplication, "objects") as applications, \
            mock.patch.object(MentorScopeGrant, "objects"), \
            mock.patch.object(dash_roles_views, "invalidate_verified_roles"), \
            mock.patch.object(dash_roles_views, "DiscordWebhooks"), \
            mock.patch.object(helper, "release_mentor_ig_links") as release:
        role_links.select_related.return_value.get.return_value = link
        applications.filter.return_value = apps
        response = dash_roles_views.UserRole.delete.__wrapped__(dash_roles_views.UserRole(), request)
    assert response.status_code == 200
    return user, release


@pytest.mark.parametrize("revoke", [_admin_revoke, _remove_mentor_role], ids=["admin-revoke", "role-removal"])
@pytest.mark.parametrize("tier", [IG, COMPANY, CAMPUS])
def test_revoking_releases_igs_for_every_tier(revoke, tier):
    app = _application("app-1", tier, ["ig-1", "ig-2"])
    user, release = revoke([app])
    release.assert_called_once_with(
        user, ["ig-1", "ig-2"], exclude_application_id="app-1", actor_user_id=ADMIN
    )


@pytest.mark.parametrize("revoke", [_admin_revoke, _remove_mentor_role], ids=["admin-revoke", "role-removal"])
def test_revoking_an_application_without_igs_releases_nothing(revoke):
    _, release = revoke([_application("app-1", CAMPUS, None)])
    release.assert_not_called()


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
