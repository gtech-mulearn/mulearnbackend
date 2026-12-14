"""remove_karma (utils/karma.py) takes karma back only from users whose award it deleted.

Deleting a learning-circle report calls it for every attendee the report named. A user whose
award row is already gone (never given, or removed by an earlier call) must keep their karma.
"""

import uuid

import pytest
from django.conf import settings
from django.db import DatabaseError

from db.task import KarmaActivityLog, TaskList, TaskType, Wallet
from tests.characterization.factories import UserFactory, WalletFactory
from utils import karma as karma_utils
from utils.karma import remove_karma

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]

AWARD = 30
START = 100


@pytest.fixture
def task():
    system = settings.SYSTEM_ADMIN_ID
    task_type = TaskType.objects.create(
        id=str(uuid.uuid4()), title=f"remove-karma-{uuid.uuid4().hex[:8]}", created_by_id=system, updated_by_id=system
    )
    return TaskList.objects.create(
        id=str(uuid.uuid4()),
        hashtag=f"#remove-karma-{uuid.uuid4().hex[:8]}",
        title="Remove karma test",
        karma=AWARD,
        type=task_type,
        created_by_id=system,
        updated_by_id=system,
    )


@pytest.fixture
def notified(monkeypatch):
    """The (recipient, karma_activity_log id) of each KARMA_REMOVED notification."""
    sent = []

    def record(notif_type, recipient_id, actor_id, task_title, karma, kal_id, entity_type=None):
        sent.append((str(recipient_id), kal_id))

    monkeypatch.setattr(karma_utils, "notify_karma_change", record)
    return sent


def learner():
    user = UserFactory()
    WalletFactory(user=user, karma=START)
    return str(user.id)


def award(user_id, task):
    return KarmaActivityLog.objects.create(
        id=str(uuid.uuid4()),
        user_id=user_id,
        task=task,
        karma=AWARD,
        created_by_id=user_id,
        updated_by_id=user_id,
        appraiser_approved=True,
        peer_approved=True,
    ).id


def karma_of(user_id):
    return Wallet.objects.get(user_id=user_id).karma


def test_a_user_with_the_award_loses_it_and_its_karma(task, notified):
    user = learner()
    row = award(user, task)

    assert remove_karma(user, task.hashtag, removed_by=user) is True

    assert not KarmaActivityLog.objects.filter(id=row).exists()
    assert karma_of(user) == START - AWARD
    assert notified == [(user, row)]


def test_a_user_without_the_award_keeps_their_karma(task, notified):
    awarded, never_awarded = learner(), learner()
    row = award(awarded, task)

    assert remove_karma([awarded, never_awarded], task.hashtag, AWARD, removed_by=awarded) is True

    assert karma_of(awarded) == START - AWARD
    assert karma_of(never_awarded) == START
    assert notified == [(awarded, row)]


def test_removing_twice_takes_the_karma_once(task, notified):
    user = learner()
    award(user, task)

    remove_karma(user, task.hashtag, removed_by=user)
    remove_karma(user, task.hashtag, removed_by=user)

    assert karma_of(user) == START - AWARD
    assert len(notified) == 1


def test_the_award_stays_when_the_wallet_update_fails(task, notified, monkeypatch):
    user = learner()
    row = award(user, task)

    class BrokenWallet:
        class objects:
            @staticmethod
            def filter(**lookups):
                raise DatabaseError("wallet update failed")

    monkeypatch.setattr(karma_utils, "Wallet", BrokenWallet)

    with pytest.raises(DatabaseError):
        remove_karma(user, task.hashtag, removed_by=user)

    assert KarmaActivityLog.objects.filter(id=row).exists()
    assert karma_of(user) == START
