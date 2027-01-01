"""GET /dashboard/user/info/ dynamic_type counts role grants only through
verified, active role links, as has_capability() does (no database)."""
from types import SimpleNamespace
from unittest import mock

import pytest

from api.dashboard.user.dash_user_serializer import UserSerializer

ACCESS = {
    "Push Notifications": {"roles": ["Fellow"], "users": []},
    "Achievement Management": {"roles": [], "users": ["user-1"]},
    "Karma Voucher": {"roles": ["Associate"], "users": []},
    None: {"roles": ["Fellow"], "users": []},
}


def _user(*links):
    rows = [
        SimpleNamespace(role=SimpleNamespace(title=title), verified=verified, is_active=active)
        for title, verified, active in links
    ]
    return SimpleNamespace(
        id="user-1",
        user_role_link_user=SimpleNamespace(all=lambda: rows),
    )


def _types(user):
    with mock.patch("utils.permission.get_all_dynamic_access", return_value=ACCESS):
        return UserSerializer().get_dynamic_type(user)


def test_a_verified_active_role_brings_its_grants():
    assert _types(_user(("Fellow", True, True))) == [
        "Achievement Management",
        "Push Notifications",
    ]


@pytest.mark.parametrize("verified,active", [(False, True), (True, False), (False, False)])
def test_an_unverified_or_inactive_role_brings_nothing(verified, active):
    # Only the direct user grant is left.
    assert _types(_user(("Fellow", verified, active))) == ["Achievement Management"]


def test_one_verified_link_is_enough_when_a_title_is_linked_twice():
    user = _user(("Fellow", False, True), ("Fellow", True, True))
    assert "Push Notifications" in _types(user)


def test_roles_still_lists_every_link():
    """Clients show pending roles from `roles`; only the grants changed."""
    user = _user(("Fellow", False, True), ("Associate", True, True))
    assert UserSerializer().get_roles(user) == ["Fellow", "Associate"]
