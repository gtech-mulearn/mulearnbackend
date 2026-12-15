"""Intern onboarding tenure validation: past join_date is allowed while end_date must remain >= today and >= join_date, and new stints cannot overlap earlier stints."""
import contextlib
import re
import uuid
from datetime import date, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest

from api.dashboard.intern.manage import interns_views
from db.intern import InternHistory, InternTeam, UserInternTeamLink
from db.user import Role, User, UserRoleLink
from utils import intern_permissions
from utils.intern_permissions import OnboardError, onboard_intern, validate_tenure
from utils.tests.unmanaged_db import UnmanagedDbTestCase, make_user
from utils.types import InternActorRole, InternStatus, RoleType

TODAY = date(2026, 12, 15)


@pytest.mark.parametrize("join_date,end_date", [
    (TODAY - timedelta(days=30), TODAY + timedelta(days=30)),
    (TODAY - timedelta(days=7), TODAY),
    (TODAY, TODAY),
    (TODAY, TODAY + timedelta(days=30)),
    (TODAY + timedelta(days=5), TODAY + timedelta(days=35)),
])
def test_validate_tenure_allows_past_present_and_future_join_dates(join_date, end_date):
    validate_tenure(join_date, end_date, today=TODAY)


@pytest.mark.parametrize("join_date,end_date,expected", [
    (None, TODAY, "join_date and end_date are required (YYYY-MM-DD)."),
    (TODAY, None, "join_date and end_date are required (YYYY-MM-DD)."),
    (TODAY - timedelta(days=5), TODAY - timedelta(days=10), "end_date can't be before join_date."),
    (TODAY + timedelta(days=10), TODAY + timedelta(days=5), "end_date can't be before join_date."),
    (TODAY - timedelta(days=10), TODAY - timedelta(days=1), "end_date can't be in the past."),
])
def test_validate_tenure_rejects_invalid_dates(join_date, end_date, expected):
    with pytest.raises(OnboardError, match=re.escape(expected)):
        validate_tenure(join_date, end_date, today=TODAY)


def test_onboard_intern_accepts_past_join_date():
    user = User(id="user-1", full_name="Alice", muid="alice@mulearn")
    team = InternTeam(id="team-1", name="Frontend", code="FE", is_active=True)
    join_date = TODAY - timedelta(days=14)
    end_date = TODAY + timedelta(days=60)
    created_link = SimpleNamespace(id="link-1", user_id=user.id, team_id=team.id)

    with mock.patch.object(intern_permissions, "ist_today", return_value=TODAY), \
            mock.patch.object(intern_permissions, "current_membership", return_value=None), \
            mock.patch.object(intern_permissions, "_lock_active_team") as lock_team, \
            mock.patch.object(intern_permissions, "user_role_titles", return_value=set()), \
            mock.patch.object(intern_permissions, "_overlapping_stint", return_value=None), \
            mock.patch.object(intern_permissions, "_join_team", return_value=created_link) as join_team, \
            mock.patch.object(intern_permissions, "grant_roles") as grant_roles, \
            mock.patch.object(intern_permissions, "record_history") as record_history:
        link, created = onboard_intern(
            user, team, "admin-1", role=InternActorRole.ADMIN.value,
            join_date=join_date, end_date=end_date,
        )

    assert created is True
    assert link is created_link
    lock_team.assert_called_once_with(team)
    join_team.assert_called_once_with(user.id, team, "admin-1", join_date, end_date)
    grant_roles.assert_called_once_with(user.id, [intern_permissions.INTERN_ROLE], "admin-1")
    assert record_history.call_args.kwargs["new"] == {
        "status": intern_permissions.ACTIVE,
        "join_date": join_date.isoformat(),
        "end_date": end_date.isoformat(),
    }


def test_onboard_intern_rejects_past_end_date_before_locking():
    user = User(id="user-1", full_name="Alice", muid="alice@mulearn")
    team = InternTeam(id="team-1", name="Frontend", code="FE", is_active=True)

    with mock.patch.object(intern_permissions, "ist_today", return_value=TODAY), \
            mock.patch.object(intern_permissions, "current_membership") as current, \
            mock.patch.object(intern_permissions, "_join_team") as join_team:
        with pytest.raises(OnboardError, match="end_date can't be in the past."):
            onboard_intern(
                user, team, "admin-1", role=InternActorRole.ADMIN.value,
                join_date=TODAY - timedelta(days=10), end_date=TODAY - timedelta(days=1),
            )

    current.assert_not_called()
    join_team.assert_not_called()


def test_manage_intern_post_allows_past_join_date():
    user = User(id="user-1", full_name="Alice", muid="alice@mulearn")
    team = InternTeam(id="team-1", name="Frontend", code="FE", is_active=True)
    join_date = TODAY - timedelta(days=10)
    end_date = TODAY + timedelta(days=30)
    created_link = SimpleNamespace(id="link-1", user_id=user.id, team_id=team.id)
    request = SimpleNamespace(data={
        "mu_id": user.muid,
        "team_id": team.id,
        "join_date": join_date.isoformat(),
        "end_date": end_date.isoformat(),
    })

    with mock.patch("utils.permission.current_roles", return_value=frozenset([RoleType.ADMIN.value])), \
            mock.patch.object(interns_views.JWTUtils, "fetch_role", return_value=[RoleType.ADMIN.value]), \
            mock.patch.object(interns_views.JWTUtils, "fetch_user_id", return_value="admin-1"), \
            mock.patch.object(User.objects, "filter") as user_filter, \
            mock.patch.object(InternTeam.objects, "filter") as team_filter, \
            mock.patch.object(interns_views.transaction, "atomic", contextlib.nullcontext), \
            mock.patch.object(intern_permissions, "ist_today", return_value=TODAY), \
            mock.patch.object(intern_permissions, "current_membership", return_value=None), \
            mock.patch.object(intern_permissions, "_lock_active_team"), \
            mock.patch.object(intern_permissions, "user_role_titles", return_value=set()), \
            mock.patch.object(intern_permissions, "_overlapping_stint", return_value=None), \
            mock.patch.object(intern_permissions, "_join_team", return_value=created_link) as join_team, \
            mock.patch.object(intern_permissions, "grant_roles"), \
            mock.patch.object(intern_permissions, "record_history"), \
            mock.patch.object(interns_views, "_serialize", return_value={"user": user.id}):
        user_filter.return_value.first.return_value = user
        team_filter.return_value.first.return_value = team
        response = interns_views.ManageInternAPI().post(request)

    assert response.status_code == 200
    assert response.data["hasError"] is False
    join_team.assert_called_once_with(user.id, team, "admin-1", join_date, end_date)


def test_manage_intern_post_rejects_past_end_date():
    user = User(id="user-1", full_name="Alice", muid="alice@mulearn")
    team = InternTeam(id="team-1", name="Frontend", code="FE", is_active=True)
    request = SimpleNamespace(data={
        "mu_id": user.muid,
        "team_id": team.id,
        "join_date": (TODAY - timedelta(days=10)).isoformat(),
        "end_date": (TODAY - timedelta(days=1)).isoformat(),
    })

    with mock.patch("utils.permission.current_roles", return_value=frozenset([RoleType.ADMIN.value])), \
            mock.patch.object(interns_views.JWTUtils, "fetch_role", return_value=[RoleType.ADMIN.value]), \
            mock.patch.object(interns_views.JWTUtils, "fetch_user_id", return_value="admin-1"), \
            mock.patch.object(User.objects, "filter") as user_filter, \
            mock.patch.object(InternTeam.objects, "filter") as team_filter, \
            mock.patch.object(interns_views.transaction, "atomic", contextlib.nullcontext), \
            mock.patch.object(intern_permissions, "ist_today", return_value=TODAY):
        user_filter.return_value.first.return_value = user
        team_filter.return_value.first.return_value = team
        response = interns_views.ManageInternAPI().post(request)

    assert response.status_code == 400
    assert response.data["hasError"] is True
    assert "end_date can't be in the past." in response.data["message"]["general"]


class TestOnboardOverlapDb(UnmanagedDbTestCase):
    MODELS = [User, Role, UserRoleLink, InternTeam, UserInternTeamLink, InternHistory]

    def setUp(self):
        super().setUp()
        self.admin = make_user("admin")
        self.intern = make_user("intern")
        Role.objects.create(
            id="role-intern", title=RoleType.INTERN.value,
            created_by=self.admin, updated_by=self.admin,
        )
        self.team_a = InternTeam.objects.create(
            id="team-a", name="Team A", code="TA", is_active=True,
            created_by=self.admin, updated_by=self.admin,
        )
        self.team_b = InternTeam.objects.create(
            id="team-b", name="Team B", code="TB", is_active=True,
            created_by=self.admin, updated_by=self.admin,
        )

    def _ended_stint(self, team, join_date, end_date, *, is_current=False):
        return UserInternTeamLink.objects.create(
            id=str(uuid.uuid4()),
            user=self.intern,
            team=team,
            intern_status=InternStatus.INACTIVE.value,
            is_current=is_current,
            exit_reason="Deactivated" if not is_current else None,
            join_date=join_date,
            end_date=end_date,
            created_by=self.admin,
            updated_by=self.admin,
        )

    def test_rejects_backdated_onboarding_overlapping_previous_team_stint(self):
        self._ended_stint(self.team_a, date(2026, 11, 1), date(2026, 12, 1))

        with mock.patch.object(intern_permissions, "ist_today", return_value=TODAY):
            with self.assertRaises(OnboardError) as ctx:
                onboard_intern(
                    self.intern, self.team_b, self.admin.id, role=InternActorRole.ADMIN.value,
                    join_date=date(2026, 11, 15), end_date=date(2027, 1, 15),
                )

        self.assertIn("Team A", str(ctx.exception))
        self.assertIn("01 Dec 2026", str(ctx.exception))
        self.assertEqual(UserInternTeamLink.objects.filter(user=self.intern).count(), 1)
        self.assertFalse(UserRoleLink.objects.filter(user=self.intern).exists())

    def test_rejects_backdated_reonboarding_overlapping_same_team_stint(self):
        self._ended_stint(self.team_a, date(2026, 11, 1), date(2026, 12, 1))

        with mock.patch.object(intern_permissions, "ist_today", return_value=TODAY):
            with self.assertRaises(OnboardError):
                onboard_intern(
                    self.intern, self.team_a, self.admin.id, role=InternActorRole.ADMIN.value,
                    join_date=date(2026, 11, 20), end_date=date(2027, 1, 15),
                )

        self.assertEqual(UserInternTeamLink.objects.filter(user=self.intern).count(), 1)

    def test_allows_same_day_handover_and_later_past_join_dates(self):
        self._ended_stint(self.team_a, date(2026, 11, 1), date(2026, 12, 1))

        with mock.patch.object(intern_permissions, "ist_today", return_value=TODAY):
            link, created = onboard_intern(
                self.intern, self.team_b, self.admin.id, role=InternActorRole.ADMIN.value,
                join_date=date(2026, 12, 1), end_date=date(2027, 1, 15),
            )

        self.assertTrue(created)
        self.assertEqual(link.team_id, self.team_b.id)
        self.assertEqual(link.join_date, date(2026, 12, 1))

    def test_ignores_cancelled_upcoming_stint_when_checking_overlap(self):
        # Upcoming stint (Dec 20..Jan 20) deactivated on Dec 15 -> end_date clamped to Dec 15.
        self._ended_stint(self.team_a, date(2026, 12, 20), TODAY)

        with mock.patch.object(intern_permissions, "ist_today", return_value=TODAY):
            link, created = onboard_intern(
                self.intern, self.team_b, self.admin.id, role=InternActorRole.ADMIN.value,
                join_date=date(2026, 12, 10), end_date=date(2027, 1, 15),
            )

        self.assertTrue(created)
        self.assertEqual(link.team_id, self.team_b.id)

    def test_leftover_current_row_without_role_blocks_overlap_without_mutating_row(self):
        leftover = self._ended_stint(self.team_a, date(2026, 11, 1), date(2026, 12, 31), is_current=True)

        with mock.patch.object(intern_permissions, "ist_today", return_value=TODAY):
            with self.assertRaises(OnboardError):
                onboard_intern(
                    self.intern, self.team_b, self.admin.id, role=InternActorRole.ADMIN.value,
                    join_date=date(2026, 12, 10), end_date=date(2027, 1, 15),
                )

        leftover.refresh_from_db()
        self.assertTrue(leftover.is_current)
        self.assertEqual(leftover.end_date, date(2026, 12, 31))

        with mock.patch.object(intern_permissions, "ist_today", return_value=TODAY):
            link, created = onboard_intern(
                self.intern, self.team_b, self.admin.id, role=InternActorRole.ADMIN.value,
                join_date=TODAY, end_date=date(2027, 1, 15),
            )

        self.assertTrue(created)
        leftover.refresh_from_db()
        self.assertFalse(leftover.is_current)
        self.assertEqual(leftover.end_date, TODAY)
        self.assertTrue(link.is_current)
