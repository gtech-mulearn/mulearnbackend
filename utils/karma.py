import uuid
from db.task import KarmaActivityLog, TaskList, Wallet
from db.user import User
from utils.utils import DateTimeUtils
from django.db import transaction
from django.db.models import F

from modules.contributions.public import record_legacy_awards, remove_legacy_awards


def notify_karma_change(notif_type, recipient_id, actor_id, task_title, karma, kal_id, entity_type=None):
    """
    Fire an individual KARMA_AWARDED/KARMA_REMOVED notification for one
    KarmaActivityLog row. Shared by every karma-writing call site in the
    codebase (utils/karma.py's own add_karma/remove_karma, plus the Intern
    module's direct KarmaActivityLog writes) so they all get the same
    behavior without duplicating the dispatch() call at each site.

    Self-triggered actions (recipient awarding karma to themselves, e.g.
    creating a Learning Circle or joining a meeting) must still notify —
    dispatch() auto-excludes the actor from the audience, and here the
    audience IS the actor, so passing actor_id in that case would silently
    drop the only recipient. Only pass it through when someone else is
    actually the one who triggered it.

    entity_type: the table kal_id belongs to. None means karma_activity_log
    (derived from notif_type); intern karma passes intern_karma_activity_log.
    """
    from api.notification.service import NotificationService
    from api.notification.audience import Audience

    effective_actor = (
        str(actor_id)
        if actor_id and str(actor_id) != str(recipient_id)
        else None
    )
    NotificationService.dispatch(
        notif_type = notif_type,
        audience   = Audience.user(str(recipient_id)),
        context    = {"karma": karma, "reason": task_title},
        entity_id  = str(kal_id),
        entity_type = entity_type,
        occurrence = "1",
        actor_id   = effective_actor,
    )


def change_wallet_karma(user_id, karma, actor_id):
    """
    Add karma (negative to take it off) to one user's wallet, creating the
    wallet if it is missing. Uses F() so concurrent changes don't overwrite
    each other; .update() skips auto_now, so the timestamps are set here.
    """
    wallet, _ = Wallet.objects.get_or_create(
        user_id=user_id, defaults={"created_by_id": actor_id, "updated_by_id": actor_id}
    )
    current_time = DateTimeUtils.get_current_utc_time()
    Wallet.objects.filter(id=wallet.id).update(
        karma=F("karma") + karma,
        karma_last_updated_at=current_time,
        updated_at=current_time,
    )


def add_karma(
    user_id: str | list[str], hashtag: str, approved_by: str, karma: int | None = None
):
    from api.notification.types import NotificationType

    task = TaskList.objects.filter(hashtag=hashtag).first()
    if not task:
        return False
    if not karma:
        karma = task.karma
    if not User.objects.filter(id=approved_by).exists():
        return False
    if isinstance(user_id, list):
        count = User.objects.filter(id__in=user_id).count()
        if count != len(user_id):
            return False
        user_ids = user_id
        kal_rows = [
            KarmaActivityLog(
                id=str(uuid.uuid4()),
                user_id=uid,
                karma=karma,
                task=task,
                updated_by_id=uid,
                created_by_id=uid,
                appraiser_approved=True,
                peer_approved=True,
                appraiser_approved_by_id=approved_by,
                peer_approved_by_id=approved_by,
                task_message_id="none",
                lobby_message_id="none",
                dm_message_id="none",
            )
            for uid in user_ids
        ]
        # The rows, their marks, the ledger and the wallets commit together (issue 0095).
        with transaction.atomic():
            KarmaActivityLog.objects.bulk_create(kal_rows)
            # The ledger moves the wallets of the users it is on for (issue 0095); the rest move here.
            on_ledger = record_legacy_awards([row.id for row in kal_rows], reason=task.title)
            Wallet.objects.filter(user_id__in=[row.user_id for row in kal_rows if row.id not in on_ledger]).update(
                karma=F("karma") + karma,
                karma_last_updated_at=DateTimeUtils.get_current_utc_time(),
                updated_at=DateTimeUtils.get_current_utc_time(),
            )
            for row in kal_rows:
                notify_karma_change(
                    NotificationType.KARMA_AWARDED, row.user_id, approved_by, task.title, karma, row.id
                )
    else:
        if not User.objects.filter(id=user_id).exists():
            return False
        with transaction.atomic():  # as above
            kal = KarmaActivityLog.objects.create(
                id=str(uuid.uuid4()),
                user_id=user_id,
                karma=karma,
                task=task,
                updated_by_id=user_id,
                created_by_id=user_id,
                appraiser_approved=True,
                peer_approved=True,
                appraiser_approved_by_id=approved_by,
                peer_approved_by_id=approved_by,
                task_message_id="none",
                lobby_message_id="none",
                dm_message_id="none",
            )

            if kal.id not in record_legacy_awards([kal.id], reason=task.title):
                # Locked: save() writes the whole row, so a change made meanwhile would be lost.
                wallet = Wallet.objects.select_for_update().filter(user_id=user_id).first()
                wallet.karma += karma
                wallet.karma_last_updated_at = DateTimeUtils.get_current_utc_time()
                wallet.updated_at = DateTimeUtils.get_current_utc_time()
                wallet.save()

            notify_karma_change(
                NotificationType.KARMA_AWARDED, user_id, approved_by, task.title, karma, kal.id
            )
    return True


def remove_karma(
    user_id: str | list[str], hashtag: str, karma: int | None = None, removed_by: str | None = None
):
    """Reverse karma awarded for a given hashtag (e.g. on report deletion).

    Each user's latest award row for the task is deleted, and only users whose row this call
    deleted are debited and notified: a user who never had the award, or whose award an
    earlier call already removed, keeps their karma. The deletes and the debit are one
    transaction, and the notifications are sent only if it commits.
    """
    from api.notification.types import NotificationType

    task = TaskList.objects.filter(hashtag=hashtag).first()
    if not task:
        return False
    if not karma:
        karma = task.karma
    user_ids = user_id if isinstance(user_id, list) else [user_id]
    if User.objects.filter(id__in=user_ids).count() != len(user_ids):
        return False
    with transaction.atomic():
        removed = []  # (user id, the id of the row deleted for them)
        for uid in user_ids:
            latest = (
                KarmaActivityLog.objects.filter(user_id=uid, task=task)
                .order_by("-created_at")
                .first()
            )
            if latest is None:
                continue
            # Nothing is deleted when a concurrent call removed the same row first; that call debits.
            deleted, _ = KarmaActivityLog.objects.filter(id=latest.id).delete()
            if not deleted:
                continue
            removed.append((uid, latest.id))
            # dispatch() writes the notification only after the transaction commits.
            notify_karma_change(
                NotificationType.KARMA_REMOVED, uid, removed_by, task.title, karma, latest.id
            )
        # The ledger takes back the awards it holds (issue 0095); the rest are debited here.
        on_ledger = remove_legacy_awards(removed, removed_by=removed_by, reason=task.title) if removed else frozenset()
        debited = [uid for uid, row_id in removed if row_id not in on_ledger]
        if debited:
            Wallet.objects.filter(user_id__in=debited).update(
                karma=F("karma") - karma,
                karma_last_updated_at=DateTimeUtils.get_current_utc_time(),
                updated_at=DateTimeUtils.get_current_utc_time(),
            )
    return True
