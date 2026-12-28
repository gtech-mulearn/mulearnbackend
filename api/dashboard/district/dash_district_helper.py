from db.organization import UserOrganizationLink
from utils.types import OrganizationType


def get_user_college_link(user_id):
    """
    The user's latest college link, or None when that college has no district.
    Callers filter by the college's district; filtering by None would match every
    college without a district instead of none.
    """
    link = UserOrganizationLink.objects.filter(
        user_id=user_id, org__org_type=OrganizationType.COLLEGE.value
    ).select_related("org").order_by("-created_at", "-id").first()
    return link if link and link.org.district_id else None
