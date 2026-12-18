"""
Shared helpers for IG Lead task authorization, Cluster Lead scoping,
audit logging (SystemActionLog), and task verification notifications.
"""
import logging

from django.db.models import Exists, OuterRef, Q

from api.notification.notifications_utils import NotificationUtils
from db.mentor import SystemActionLog
from db.skill import TaskSkillLink
from db.task import InterestGroup, TaskList
from db.user import User, UserRoleLink
from utils.types import InterestGroupStatus, RoleType

logger = logging.getLogger(__name__)

_IG_LEAD_SUFFIX = RoleType.IG_LEAD_ROLE("")
_CLUSTER_LEAD_SUFFIX = RoleType.IG_CLUSTER_LEAD_ROLE("")


def get_user_ig_lead_codes(user_id: str) -> list[str]:
    """Return active, verified IG codes for which `user_id` holds `{code} IGLead`."""
    titles = UserRoleLink.objects.filter(
        user_id=user_id,
        is_active=True,
        verified=True,
        revoked_at__isnull=True,
        role__title__endswith=_IG_LEAD_SUFFIX,
    ).values_list("role__title", flat=True)
    return sorted({title[: -len(_IG_LEAD_SUFFIX)] for title in titles if title.endswith(_IG_LEAD_SUFFIX)})


def get_user_ig_lead_igs(user_id: str):
    """Return active InterestGroup queryset for IGs led by `user_id`."""
    codes = get_user_ig_lead_codes(user_id)
    if not codes:
        return InterestGroup.objects.none()
    return InterestGroup.objects.filter(
        status=InterestGroupStatus.ACTIVE.value,
        code__in=codes,
    )


def is_ig_lead_for_ig(user_id: str, ig: InterestGroup) -> bool:
    """True if `user_id` holds an active, verified `{ig.code} IGLead` role."""
    if not ig:
        return False
    return UserRoleLink.objects.filter(
        user_id=user_id,
        is_active=True,
        verified=True,
        revoked_at__isnull=True,
        role__title=RoleType.IG_LEAD_ROLE(ig.code),
    ).exists()


def has_any_ig_lead_role(user_id: str, jwt_roles=None) -> bool:
    """True if user holds any `{code} IGLead` role in DB (or JWT fallback for read-only dropdowns)."""
    if get_user_ig_lead_codes(user_id):
        return True
    if jwt_roles:
        return (
            RoleType.IG_LEAD.value in jwt_roles
            or any(role.endswith(_IG_LEAD_SUFFIX) for role in jwt_roles)
        )
    return False


def get_user_cluster_lead_categories(user_id: str) -> list[str]:
    """Return lowercase IG cluster categories for which `user_id` holds `{cluster} ClusterLead`."""
    titles = UserRoleLink.objects.filter(
        user_id=user_id,
        is_active=True,
        verified=True,
        revoked_at__isnull=True,
        role__title__iendswith=_CLUSTER_LEAD_SUFFIX,
    ).values_list("role__title", flat=True)
    suffix_len = len(_CLUSTER_LEAD_SUFFIX)
    return sorted({
        title[:-suffix_len].strip().lower()
        for title in titles
        if len(title) > suffix_len and title.lower().endswith(_CLUSTER_LEAD_SUFFIX.lower())
    })


def is_admin_user(user_id: str, jwt_roles=None) -> bool:
    """True if user is an active Admin in JWT roles or UserRoleLink."""
    if jwt_roles and RoleType.ADMIN.value in jwt_roles:
        return True
    return UserRoleLink.objects.filter(
        user_id=user_id,
        is_active=True,
        verified=True,
        revoked_at__isnull=True,
        role__title=RoleType.ADMIN.value,
    ).exists()


def ig_lead_submission_exists() -> Exists:
    """Exists subquery matching tasks logged with submission_source='ig_lead'."""
    return Exists(
        SystemActionLog.objects.filter(
            entity_name="task_list",
            entity_id=OuterRef("id"),
            action_type__in=[
                SystemActionLog.ActionType.TASK_CREATE.value,
                SystemActionLog.ActionType.TASK_UPDATE.value,
                SystemActionLog.ActionType.TASK_RESUBMIT.value,
            ],
            new_data__submission_source="ig_lead",
        )
    )


def ig_lead_task_filter_q() -> Q:
    """
    Match tasks submitted by IG Leads while excluding Company, Mentor,
    Event, and Platform tasks (even when tagged with an IG).
    """
    has_ig_lead_role = Exists(
        UserRoleLink.objects.filter(
            user_id=OuterRef("requested_by_id"),
            role__title__endswith=_IG_LEAD_SUFFIX,
            is_active=True,
            verified=True,
            revoked_at__isnull=True,
        )
    )
    has_mentor_role = Exists(
        UserRoleLink.objects.filter(
            user_id=OuterRef("requested_by_id"),
            role__title=RoleType.MENTOR.value,
        )
    )
    has_company_role = Exists(
        UserRoleLink.objects.filter(
            user_id=OuterRef("requested_by_id"),
            role__title=RoleType.COMPANY.value,
        )
    )
    return ig_lead_submission_exists() | (
        Q(
            ig__isnull=False,
            submitted_by_company__isnull=True,
            event_fk__isnull=True,
            requested_by__isnull=False,
            requested_by__company_profile__isnull=True,
        )
        & has_ig_lead_role
        & ~has_mentor_role
        & ~has_company_role
    )


def is_ig_lead_submitted_task(task: TaskList) -> bool:
    """Return True only when `task` belongs to the IG Lead submission flow."""
    if (
        not task
        or task.submitted_by_company_id is not None
        or task.event_fk_id is not None
        or task.requested_by_id is None
    ):
        return False
    return TaskList.objects.filter(id=task.id).filter(ig_lead_task_filter_q()).exists()


def build_task_snapshot(task: TaskList, submission_source: str = None) -> dict:
    """Build a JSON-serializable state snapshot of a TaskList row for audit history."""
    cache = getattr(task, "_prefetched_objects_cache", {})
    if "skill_links" in cache:
        skill_ids = sorted(str(link.skill_id) for link in task.skill_links.all() if link.skill_id)
    else:
        skill_ids = sorted(
            str(sid) for sid in TaskSkillLink.objects.filter(task_id=task.id).values_list("skill_id", flat=True)
        )

    snapshot = {
        "id": str(task.id),
        "title": task.title,
        "hashtag": task.hashtag,
        "description": task.description,
        "karma": task.karma,
        "ig_id": str(task.ig_id) if task.ig_id else None,
        "ig_name": task.ig.name if task.ig_id and task.ig else None,
        "ig_category": task.ig.category if task.ig_id and task.ig else None,
        "type_id": str(task.type_id) if task.type_id else None,
        "level_id": str(task.level_id) if task.level_id else None,
        "channel_id": str(task.channel_id) if task.channel_id else None,
        "discord_link": task.discord_link,
        "skill_ids": skill_ids,
        "active": bool(task.active),
        "approval_status": task.approval_status,
        "rejection_reason": task.rejection_reason,
        "usage_count": task.usage_count,
        "variable_karma": bool(task.variable_karma),
        "bonus_karma": task.bonus_karma,
        "bonus_time": task.bonus_time.isoformat() if task.bonus_time else None,
        "is_deleted": bool(task.is_deleted),
        "requested_by_id": str(task.requested_by_id) if task.requested_by_id else None,
        "reviewed_by_admin_id": str(task.reviewed_by_admin_id) if task.reviewed_by_admin_id else None,
    }
    if submission_source:
        snapshot["submission_source"] = submission_source
    return snapshot


def log_task_action(
    action_type: str,
    task: TaskList,
    actor_user: User,
    subject_user: User = None,
    old_data: dict = None,
    new_data: dict = None,
    remarks: str = None,
):
    """Persist an audit log entry in SystemActionLog for a TaskList lifecycle event."""
    return SystemActionLog.objects.create(
        action_type=action_type,
        actor_user=actor_user,
        subject_user=subject_user or task.requested_by,
        ig=task.ig,
        entity_name="task_list",
        entity_id=str(task.id),
        old_data=old_data,
        new_data=new_data,
        remarks=remarks[:500] if remarks else None,
    )


def notify_cluster_leads_for_task(task: TaskList, actor_user: User, is_resubmission: bool = False):
    """
    Notify active Cluster IG Leads for `task.ig.category` when an IG task is
    submitted or resubmitted. Falls back to notifying Admins if no Cluster IG Lead
    is assigned to that cluster yet.
    """
    if not task.ig or not actor_user:
        return

    cluster = (task.ig.category or "").strip().lower()
    try:
        recipient_links = UserRoleLink.objects.filter(
            role__title__iexact=RoleType.IG_CLUSTER_LEAD_ROLE(cluster),
            is_active=True,
            verified=True,
            revoked_at__isnull=True,
        ).select_related("user")

        recipients = [
            link.user
            for link in recipient_links
            if link.user_id and str(link.user_id) != str(actor_user.id)
        ]

        if not recipients:
            admin_links = UserRoleLink.objects.filter(
                role__title=RoleType.ADMIN.value,
                is_active=True,
                verified=True,
                revoked_at__isnull=True,
            ).select_related("user")
            recipients = [
                link.user
                for link in admin_links
                if link.user_id and str(link.user_id) != str(actor_user.id)
            ]
    except Exception:
        logger.exception("Failed to resolve reviewer recipients for task %s", task.id)
        return

    action_label = "resubmitted" if is_resubmission else "submitted"
    title = ("IG Task Resubmitted" if is_resubmission else "New IG Task Pending")[:50]
    description = (
        f"{actor_user.full_name} {action_label} '{task.title}' "
        f"({task.ig.name}) for verification."
    )[:200]
    url = f"/dashboard/tasks/pending/{task.id}/"[:100]

    seen_ids = set()
    for recipient in recipients:
        if recipient.id in seen_ids:
            continue
        seen_ids.add(recipient.id)
        try:
            NotificationUtils.insert_notification(
                user=recipient,
                title=title,
                description=description,
                button="Review",
                url=url,
                created_by=actor_user,
            )
        except Exception:
            logger.exception("Failed to notify reviewer %s for task %s", recipient.id, task.id)


def notify_task_submitter(
    task: TaskList,
    actor_user: User,
    title: str,
    description: str,
    button: str = "View",
    url: str = None,
):
    """Notify the submitting IG Lead of a review decision or reviewer deletion."""
    if not task.requested_by or not actor_user:
        return
    if str(task.requested_by_id) == str(actor_user.id):
        return

    try:
        NotificationUtils.insert_notification(
            user=task.requested_by,
            title=title[:50],
            description=description[:200],
            button=button[:10] if button else None,
            url=url[:100] if url else None,
            created_by=actor_user,
        )
    except Exception:
        logger.exception("Failed to notify submitter %s for task %s", task.requested_by_id, task.id)
