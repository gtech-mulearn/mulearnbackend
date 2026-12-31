"""Role groups and the caller of campus score endpoints, kept in one place."""
from db.user import User
from utils.permission import JWTUtils
from utils.types import RoleType

CAMPUS_LEAD_ROLES = [RoleType.CAMPUS_LEAD.value]
# Reviewers: Campus Activation Team and Admin. They also manage CVP tasks.
REVIEWER_ROLES = [RoleType.CAMPUS_ACTIVATION_TEAM.value, RoleType.ADMIN.value]
CVP_MANAGER_ROLES = REVIEWER_ROLES
# Admin only.
REVOKE_ROLES = [RoleType.ADMIN.value]
LOG_ROLES = [RoleType.ADMIN.value]


def current_user(request):
    return User.objects.get(id=JWTUtils.fetch_user_id(request))
