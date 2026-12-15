"""Authorization: one @policy per action of this module."""

from dataclasses import dataclass

from building_blocks.authz.core import GLOBAL_SCOPE, IG_SCOPE, MEMBER, Principal, policy, scope_covers

APPRAISER = "Appraiser"  # the role's title (utils.types.RoleType.APPRAISER)
ADMINS = "Admins"  # utils.types.RoleType.ADMIN
DISCORD_MODERATOR = "Discord Moderator"  # utils.types.RoleType.DISCORD_MANAGER


@policy("contributions.record_submission")
def can_record_submission(grant, resource=None) -> bool:
    """Any member records their own submissions: every active user holds MEMBER (authz.core)."""
    return grant.role == MEMBER and grant.scope_type == GLOBAL_SCOPE


@policy("contributions.peer_approve")
def can_peer_approve(grant, submission=None) -> bool:
    """Any member peer-approves another member's submission. The command refuses their own
    (SelfApprovalNotAllowed), whatever their grants."""
    return grant.role == MEMBER and grant.scope_type == GLOBAL_SCOPE


@policy("contributions.appraise")
def can_appraise(grant, submission) -> bool:
    """An Appraiser grant covers submissions for tasks in its interest group, or every submission if
    it is global. ``submission.ig_id`` is its task's interest group, None if the task has none."""
    return grant.role == APPRAISER and scope_covers(grant, IG_SCOPE, submission.ig_id)


@policy("contributions.reverse")
def can_reverse(grant, entry=None) -> bool:
    """Only an admin reverses an award or an adjustment: a global Admins grant."""
    return grant.role == ADMINS and grant.scope_type == GLOBAL_SCOPE


@policy("contributions.penalize")
def can_penalize(grant, member=None) -> bool:
    """A Discord Moderator or an admin penalises a member: a global grant of either."""
    return grant.role in (DISCORD_MODERATOR, ADMINS) and grant.scope_type == GLOBAL_SCOPE


@policy("contributions.adjust")
def can_adjust(grant, member=None) -> bool:
    """Only an admin corrects a balance: a global Admins grant. The command refuses their own."""
    return grant.role == ADMINS and grant.scope_type == GLOBAL_SCOPE


@dataclass(frozen=True)
class AppraiserScope:
    """The submissions contributions.appraise lets a principal decide, in a form a query can use:
    every one, or those whose task is in one of ``ig_ids``."""

    everything: bool
    ig_ids: frozenset[str]

    @property
    def empty(self) -> bool:
        return not self.everything and not self.ig_ids


def appraiser_scope(principal: Principal) -> AppraiserScope:
    """can_appraise, grant by grant, turned into a scope. Only verified Appraiser grants count, as in
    require(); a global one covers everything, and an interest-group one its group."""
    grants = [grant for grant in principal.grants if grant.verified and grant.role == APPRAISER]
    if any(grant.scope_type == GLOBAL_SCOPE for grant in grants):
        return AppraiserScope(everything=True, ig_ids=frozenset())
    return AppraiserScope(
        everything=False, ig_ids=frozenset(grant.scope_id for grant in grants if grant.scope_type == IG_SCOPE)
    )
