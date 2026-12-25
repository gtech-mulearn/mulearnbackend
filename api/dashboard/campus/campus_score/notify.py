"""Review notifications go to the campus's current Campus Lead, not the
submission's creator: after a lead handover, only the new lead can act on them."""
from api.notification.audience import Audience
from api.notification.service import NotificationService
from db.user import UserRoleLink
from utils.types import RoleType


def current_campus_lead_ids(org_id):
    return list(
        UserRoleLink.objects.filter(
            role__title=RoleType.CAMPUS_LEAD.value,
            verified=True,
            user__suspended_at__isnull=True,
            user__user_organization_link_user__org_id=org_id,
            user__user_organization_link_user__verified=True,
        ).values_list("user_id", flat=True).distinct()
    )


def notify_campus_lead(submission, notif_type, actor, occurrence, **context):
    """Call inside the review transaction; dispatch writes after it commits."""
    lead_ids = current_campus_lead_ids(submission.org_id)
    if not lead_ids:
        return
    NotificationService.dispatch(
        notif_type=notif_type,
        audience=Audience.users([str(user_id) for user_id in lead_ids]),
        context={"title": submission.title, **context},
        entity_id=str(submission.id),
        occurrence=str(occurrence),
        actor_id=str(actor.id),
    )
