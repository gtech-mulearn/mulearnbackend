"""contributions.appraise and the appraiser scope the queue uses (issue 0087), and
contributions.reverse (issue 0085), contributions.penalize and contributions.adjust (issue 0086).
No database."""

from types import SimpleNamespace

from hypothesis import given, settings
from hypothesis import strategies as st

from building_blocks.authz.core import CHAPTER_SCOPE, GLOBAL_SCOPE, IG_SCOPE, Grant, Principal, allows
from modules.contributions.policies import ADMINS, APPRAISER, DISCORD_MODERATOR, appraiser_scope

IGS = ["ig-a", "ig-b", "IG-A"]


def grant(role=APPRAISER, scope_type=GLOBAL_SCOPE, scope_id="", status="verified"):
    return Grant(role, scope_type, scope_id, status)


grants = st.one_of(
    st.builds(
        grant,
        role=st.sampled_from([APPRAISER, "Mentor", "IG Lead", "appraiser"]),
        scope_type=st.just(GLOBAL_SCOPE),
        status=st.sampled_from(["verified", "pending"]),
    ),
    st.builds(
        grant,
        role=st.sampled_from([APPRAISER, "Mentor"]),
        scope_type=st.sampled_from([IG_SCOPE, CHAPTER_SCOPE]),
        scope_id=st.sampled_from(IGS),
        status=st.sampled_from(["verified", "pending"]),
    ),
)


@settings(max_examples=2000)
@given(st.lists(grants, max_size=4), st.sampled_from([*IGS, "ig-c", None]))
def test_the_queue_scope_is_the_appraise_policy(held, ig_id):
    principal = Principal("appraiser-1", tuple(held))
    scope = appraiser_scope(principal)

    in_scope = scope.everything or ig_id in scope.ig_ids
    assert in_scope == allows(principal, "contributions.appraise", SimpleNamespace(ig_id=ig_id))


def test_a_global_appraiser_appraises_everything():
    scope = appraiser_scope(Principal("u", (grant(),)))

    assert scope.everything and not scope.empty
    assert allows(Principal("u", (grant(),)), "contributions.appraise", SimpleNamespace(ig_id=None))


def test_an_interest_group_appraiser_appraises_their_groups_only():
    principal = Principal("u", (grant(scope_type=IG_SCOPE, scope_id="ig-a"), grant("Mentor", IG_SCOPE, "ig-b")))

    assert appraiser_scope(principal).ig_ids == {"ig-a"}
    assert not allows(principal, "contributions.appraise", SimpleNamespace(ig_id="ig-b"))


def test_no_verified_appraiser_grant_is_an_empty_scope():
    principal = Principal("u", (grant(status="pending"), grant("Mentor")))

    assert appraiser_scope(principal).empty


def test_only_a_global_admin_reverses():
    def reverses(*held):
        return allows(Principal("u", held), "contributions.reverse")

    assert reverses(grant(ADMINS))
    assert not reverses(grant(ADMINS, status="pending"))
    assert not reverses(grant(ADMINS, IG_SCOPE, "ig-a"))
    assert not reverses(grant(), grant("Mentor"), grant("admins"))


def test_a_global_moderator_or_admin_penalizes():
    def penalizes(*held):
        return allows(Principal("u", held), "contributions.penalize")

    assert penalizes(grant(DISCORD_MODERATOR)) and penalizes(grant(ADMINS))
    assert not penalizes(grant(DISCORD_MODERATOR, IG_SCOPE, "ig-a"))
    assert not penalizes(grant(DISCORD_MODERATOR, status="pending"))
    assert not penalizes(grant(), grant("Mentor"), grant("discord moderator"))


def test_only_a_global_admin_adjusts():
    def adjusts(*held):
        return allows(Principal("u", held), "contributions.adjust")

    assert adjusts(grant(ADMINS))
    assert not adjusts(grant(DISCORD_MODERATOR))
    assert not adjusts(grant(ADMINS, IG_SCOPE, "ig-a"))
