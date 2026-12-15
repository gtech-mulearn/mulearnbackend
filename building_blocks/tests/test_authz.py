"""Principals, grants and the policy registry (issue 0027, ADR-007). No database: grants are built
here, or load_grants is replaced. tests/mysql/test_principals.py reads them from user_role_link."""

import itertools

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from rest_framework.permissions import BasePermission

from building_blocks.api import MuLearnAPIView, PublicAPIView
from building_blocks.authz import core
from building_blocks.authz.core import (
    ANONYMOUS,
    GLOBAL_SCOPE,
    IG_SCOPE,
    Grant,
    NotAllowed,
    Principal,
    allows,
    policies,
    policy,
    principal_of,
    require,
    scope_covers,
)
from building_blocks.errors import registry
from building_blocks.tests.test_api_views import USER_ID, call, token  # call() resets the request context


def verified(role, scope_type=GLOBAL_SCOPE, scope_id=""):
    return Grant(role=role, scope_type=scope_type, scope_id=scope_id, status="verified")


@pytest.fixture
def action():
    """A fresh action with a policy: a verified Appraiser, globally or for the resource's interest group."""
    # Actions are letters and underscores, so the counter is spelled in letters: 0 -> a, 12 -> bc.
    names = ("probe.action_" + "".join(chr(ord("a") + int(d)) for d in str(n)) for n in itertools.count())
    registered = []

    def make(fn=None):
        name = next(name for name in names if name not in core._policies)
        policy(name)(fn or (lambda grant, ig_id: grant.role == "Appraiser" and scope_covers(grant, IG_SCOPE, ig_id)))
        registered.append(name)
        return name

    yield make
    for name in registered:
        core._policies.pop(name, None)


# Grants and principals


def test_a_global_grant_has_no_scope_id_and_any_other_has_one():
    verified("Student")
    verified("Mentor", IG_SCOPE, "ig-1")
    for scope_type, scope_id in ((GLOBAL_SCOPE, "x"), (IG_SCOPE, ""), ("campus", "")):
        with pytest.raises(ValueError):
            verified("Mentor", scope_type, scope_id)


@pytest.mark.parametrize("scope_type", ["planet", "", None, "IG"])
def test_a_grant_has_a_known_scope_type(scope_type):
    with pytest.raises(ValueError):
        verified("Mentor", scope_type, "x")


def test_a_grant_names_its_role():
    with pytest.raises(ValueError):
        verified("")


def test_only_the_verified_status_is_verified():
    assert verified("Student").verified
    for status in ("pending", "rejected", "revoked", "Verified", "", None):
        assert not Grant(role="Student", scope_type=GLOBAL_SCOPE, scope_id="", status=status).verified


def test_a_principals_grants_are_a_tuple_of_grants():
    Principal(user_id="u", grants=(verified("Student"),))
    for grants in ([verified("Student")], ("Student",), None):
        with pytest.raises(TypeError):
            Principal(user_id="u", grants=grants)


# The registry


@pytest.mark.parametrize("name", ["appraise", "Contributions.appraise", "contributions.", "a.b.c", "x-y.z", None])
def test_an_action_is_module_dot_action(name):
    with pytest.raises(ValueError):
        policy(name)


def test_an_action_has_one_policy(action):
    name = action()

    with pytest.raises(ValueError, match="already has a policy"):
        policy(name)(lambda grant, resource: True)


def test_a_policy_is_a_function(action):
    with pytest.raises(TypeError):
        policy("probe.not_callable")("yes")
    assert "probe.not_callable" not in policies()


def test_policies_is_a_copy(action):
    name = action()
    policies().pop(name)

    assert name in policies()


def test_an_unregistered_action_fails_loudly():
    with pytest.raises(LookupError, match="No policy"):
        require(Principal(user_id="u", grants=(verified("Admins"),)), "probe.nobody_registered_this")


# Decisions


def test_a_verified_grant_whose_policy_allows_authorizes(action):
    name = action()

    require(Principal(user_id="u", grants=(verified("Appraiser"),)), name, resource="ig-1")
    require(Principal(user_id="u", grants=(verified("Appraiser", IG_SCOPE, "ig-1"),)), name, resource="ig-1")


@pytest.mark.parametrize("status", ["pending", "rejected", "revoked", "inactive", "", "VERIFIED"])
def test_a_grant_that_isnt_verified_never_authorizes(action, status):
    name = action(lambda grant, resource: True)
    principal = Principal(user_id="u", grants=(Grant("Admins", GLOBAL_SCOPE, "", status),))

    with pytest.raises(NotAllowed):
        require(principal, name)


def test_an_interest_group_grant_covers_its_group_only(action):
    name = action()
    principal = Principal(user_id="u", grants=(verified("Appraiser", IG_SCOPE, "ig-1"),))

    assert allows(principal, name, "ig-1")
    assert not allows(principal, name, "ig-2")
    assert not allows(principal, name, None)  # a task with no interest group: global grants only


def test_anonymous_is_allowed_nothing(action):
    with pytest.raises(NotAllowed):
        require(ANONYMOUS, action(lambda grant, resource: True))


def test_only_a_policy_returning_true_allows(action):
    name = action(lambda grant, resource: "yes")

    assert not allows(Principal(user_id="u", grants=(verified("Admins"),)), name)


def test_a_principal_is_required(action):
    with pytest.raises(TypeError):
        allows({"user_id": "u"}, action())


def test_a_refusal_is_a_registered_403():
    assert (NotAllowed.code, NotAllowed.http_status) == ("identity_access.forbidden", 403)
    assert registry()["identity_access.forbidden"] is NotAllowed


@pytest.mark.parametrize(
    ("grant", "scope_type", "scope_id", "covered"),
    [
        (verified("Admins"), IG_SCOPE, "ig-1", True),
        (verified("Admins"), IG_SCOPE, None, True),
        (verified("Mentor", IG_SCOPE, "ig-1"), IG_SCOPE, "ig-1", True),
        (verified("Mentor", IG_SCOPE, "ig-1"), IG_SCOPE, "ig-2", False),
        (verified("Mentor", IG_SCOPE, "ig-1"), "campus", "ig-1", False),  # same id, another kind of scope
        (verified("Mentor", IG_SCOPE, "ig-1"), IG_SCOPE, "", False),
        (verified("Lead", "chapter_path", "IN/KL"), "chapter_path", "IN/KL", True),
        (verified("Lead", "chapter_path", "IN/KL"), "chapter_path", "IN/KL/EKM/c-1a2b", True),
        (verified("Lead", "chapter_path", "IN/KL"), "chapter_path", "IN/KLX", False),
        (verified("Lead", "chapter_path", "IN/KL"), "chapter_path", "IN", False),
    ],
)
def test_scope_covers(grant, scope_type, scope_id, covered):
    assert scope_covers(grant, scope_type, scope_id) is covered


# The union rule: a set of grants allows exactly what one of its grants allows alone.

ROLES = ("Student", "Mentor", "Appraiser", "Admins")
SCOPES = ((GLOBAL_SCOPE, ""), (IG_SCOPE, "ig-1"), (IG_SCOPE, "ig-2"), ("campus", "c-1"))
STATUSES = ("verified", "verified", "pending", "rejected")
grants = st.builds(
    lambda role, scope, status: Grant(role=role, scope_type=scope[0], scope_id=scope[1], status=status),
    st.sampled_from(ROLES),
    st.sampled_from(SCOPES),
    st.sampled_from(STATUSES),
)
# A random policy: the (role, scope type, scope id, resource) combinations it allows.
policy_tables = st.frozensets(
    st.tuples(st.sampled_from(ROLES), st.sampled_from(SCOPES), st.sampled_from(("r-1", "r-2"))), max_size=12
)


@settings(max_examples=10_000, deadline=None)
@given(held=st.lists(grants, max_size=6).map(tuple), table=policy_tables, resource=st.sampled_from(("r-1", "r-2")))
def test_a_set_of_grants_allows_exactly_what_one_grant_allows_alone(held, table, resource):
    name = "probe.union"
    core._policies[name] = lambda grant, r: (grant.role, (grant.scope_type, grant.scope_id), r) in table
    try:
        together = allows(Principal(user_id="u", grants=held), name, resource)
        alone = any(allows(Principal(user_id="u", grants=(grant,)), name, resource) for grant in held)
        expected = any(
            grant.verified and (grant.role, (grant.scope_type, grant.scope_id), resource) in table for grant in held
        )
    finally:
        del core._policies[name]

    assert together == alone == expected


# principal_of and request.principal


class Caller:
    """A request with a caller, as DRF builds one."""

    def __init__(self, user_id=None):
        self.user = type("User", (), {"is_authenticated": bool(user_id), "user_id": user_id})()


@pytest.fixture
def loads(monkeypatch):
    calls = []

    def load(user_id):
        calls.append(user_id)
        return (verified("Appraiser", IG_SCOPE, "ig-1"),)

    monkeypatch.setattr(core, "load_grants", load)
    return calls


def test_a_caller_without_a_valid_token_is_anonymous(loads):
    assert principal_of(Caller()) is ANONYMOUS
    assert loads == []


def test_the_grants_load_once_per_request(loads):
    request = Caller("u-1")

    first, second = principal_of(request), principal_of(request)

    assert first is second
    assert first == Principal(user_id="u-1", grants=(verified("Appraiser", IG_SCOPE, "ig-1"),))
    assert loads == ["u-1"]


def test_another_caller_on_the_same_request_loads_again(loads):
    request = Caller("u-1")
    principal_of(request)
    request.user.user_id = "u-2"

    assert principal_of(request).user_id == "u-2"
    assert loads == ["u-1", "u-2"]


class SeesGrants(BasePermission):
    """A permission class that reads grants, as an early 403 would."""

    seen = []

    def has_permission(self, request, view):
        SeesGrants.seen.append(request.principal.grants)
        return True


class Decides(MuLearnAPIView):
    permission_classes = (MuLearnAPIView.permission_classes[0], SeesGrants)

    def get(self, request):
        return self.ok({"userId": request.principal.user_id, "roles": [g.role for g in request.principal.grants]})


class Lists(PublicAPIView):
    public_reason = "A test endpoint that never decides."

    def get(self, request):
        return self.ok({})


def test_the_view_sets_request_principal_before_the_permission_classes(loads):
    SeesGrants.seen.clear()

    response = call(Decides, f"Bearer {token()}")

    assert response.status_code == 200
    assert response.data["response"] == {"userId": USER_ID, "roles": ["Appraiser"]}
    assert SeesGrants.seen == [(verified("Appraiser", IG_SCOPE, "ig-1"),)]
    assert loads == [USER_ID]


def test_a_view_that_never_decides_loads_no_grants(loads):
    response = call(Lists, f"Bearer {token()}")

    assert response.status_code == 200
    assert loads == []
