"""Review notifications go to the campus's current Campus Lead, not the
submission's creator: after a lead handover, only the new lead can act on them."""
from django.db import transaction

from api.notification.audience import Audience
from api.notification.service import NotificationService
from api.notification.templates import render_template
from db.notification import Notification
from db.user import UserRoleLink
from utils.types import RoleType

BODY_LIMIT = Notification._meta.get_field("description").max_length


def _fit_note(notif_type, context):
    """Shorten the note so the in-app body fits notification.description. The
    insert is an INSERT IGNORE, so MySQL would cut a long body without an error.
    The full note stays on the submission."""
    note = context.get("note")
    if not note:
        return context
    rendered = render_template(notif_type, "IN_APP", {**context, "note": ""})
    if rendered is None:
        return context
    room = BODY_LIMIT - len(rendered["body"])
    if len(note) <= room:
        return context
    return {**context, "note": note[:room - 1].rstrip() + "…"}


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
    """Call inside the review transaction; dispatch runs after it commits. A
    failure there is logged, because the review is already saved."""
    lead_ids = current_campus_lead_ids(submission.org_id)
    if not lead_ids:
        return
    message = {
        "notif_type": notif_type,
        "audience": Audience.users([str(user_id) for user_id in lead_ids]),
        "context": _fit_note(notif_type, {"title": submission.title, **context}),
        "entity_id": str(submission.id),
        "occurrence": str(occurrence),
        "actor_id": str(actor.id),
    }
    # Outside a transaction dispatch writes at once, so robust covers the write.
    transaction.on_commit(lambda: NotificationService.dispatch(**message), robust=True)
