"""utils/karma.py's add_karma and remove_karma, with contributions.ledger_writes off and on (issue 0095).

Each test runs twice. Off, the helpers write what they wrote before the ledger: the karma rows, the
wallet change, the notifications, and on the new rows only the classifier's marks. On, the ledger
moves the wallets of the users it holds awards for, and each wallet stays equal to its ledger sum:
a user made while the flag is on starts with the opening entry the backfill (issue 0094) gives them.
The flag store is an in-memory cache, so a flag change shows at once.
"""

import uuid

import pytest
from django.conf import settings
from django.db import connection
from django.db.models import Sum
from django.test.utils import CaptureQueriesContext

from api.notification.types import NotificationType
from building_blocks import flags
from building_blocks.cache import state
from db.task import KarmaActivityLog, Wallet
from modules.contributions import public
from modules.contributions.data.models import KarmaActivityLogRow, LedgerEntryRow
from modules.contributions.flags import LEDGER_WRITES
from modules.contributions.policies import ADMINS
from modules.contributions.tests.mysql.support import an_entry
from modules.contributions.tests.services.support import holding
from tests.characterization import factories
from utils import karma as karma_utils
from utils.karma import add_karma, remove_karma

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]

START = 100
TASK_KARMA = 50
GIVEN = 20
LOCAL = {
    alias: {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": f"utils-karma-{alias}"}
    for alias in ("default", "state")
}


@pytest.fixture(autouse=True)
def flag_store(settings):
    settings.CACHES = LOCAL
    state.delete(flags.SNAPSHOT_KEY)


def set_ledger_writes(on):
    flags.set_flag(LEDGER_WRITES, 100 if on else 0, reason="issue 0095 test", actor=settings.SYSTEM_ADMIN_ID)
    # set_flag forgets the 30 s snapshot when its transaction commits, and a test's never does.
    state.delete(flags.SNAPSHOT_KEY)


@pytest.fixture(params=[False, True], ids=["flag off", "flag on"])
def ledger_on(request):
    set_ledger_writes(request.param)
    return request.param


@pytest.fixture
def task():
    ig = factories.InterestGroupFactory()
    org = factories.OrganizationFactory()
    return factories.TaskListFactory(karma=TASK_KARMA, ig=ig, org=org)


@pytest.fixture
def approver():
    return str(factories.UserFactory().id)


@pytest.fixture
def notified(monkeypatch):
    """Each notification as (type, recipient, actor, task title, karma, karma_activity_log id)."""
    sent = []

    def record(notif_type, recipient_id, actor_id, task_title, karma, kal_id, entity_type=None):
        sent.append((notif_type, str(recipient_id), actor_id, task_title, karma, str(kal_id)))

    monkeypatch.setattr(karma_utils, "notify_karma_change", record)
    return sent


def learner(karma=START):
    """A user with a wallet. While the flag is on for them, the backfill has given them an opening entry."""
    user = factories.UserFactory()
    factories.WalletFactory(user=user, karma=karma)
    user_id = str(user.id)
    if flags.is_on(LEDGER_WRITES, user_id=user_id):
        an_entry(user_id, amount=karma, source="opening", source_ref=f"opening:{user_id}", entry_type="opening")
    return user_id


def wallet(user_id):
    return Wallet.objects.get(user_id=user_id).karma


def ledger_sum(user_id):
    return LedgerEntryRow.objects.filter(user_id=user_id).aggregate(total=Sum("amount"))["total"]


def ledger(user_id):
    """The user's entries after their opening: (type, amount, source, source_ref, submission)."""
    return [
        (e.entry_type, e.amount, e.source, e.source_ref, e.submission_id)
        for e in LedgerEntryRow.objects.filter(user_id=user_id).exclude(entry_type="opening").order_by("id")
    ]


def rows(user_id, task):
    return list(KarmaActivityLog.objects.filter(user_id=user_id, task=task).order_by("created_at", "id"))


def marks(row_id):
    row = KarmaActivityLogRow.objects.get(id=row_id)
    return (row.source, row.source_ref, row.status, row.award_generation)


def written(row):
    return (
        row.karma,
        row.appraiser_approved,
        row.peer_approved,
        str(row.appraiser_approved_by_id),
        str(row.peer_approved_by_id),
        str(row.created_by_id),
        str(row.updated_by_id),
        row.task_message_id,
        row.lobby_message_id,
        row.dm_message_id,
    )


def balanced(*user_ids):
    """Each wallet equals its ledger sum."""
    return all(wallet(user_id) == ledger_sum(user_id) for user_id in user_ids)


# add_karma


def test_add_karma_to_one_user(ledger_on, task, approver, notified):
    user = learner()

    assert add_karma(user, task.hashtag, approver, GIVEN) is True

    [row] = rows(user, task)
    assert written(row) == (GIVEN, True, True, approver, approver, user, user, "none", "none", "none")
    assert marks(row.id) == ("legacy", f"kal:{row.id}", "approved", 1)
    assert wallet(user) == START + GIVEN
    assert notified == [(NotificationType.KARMA_AWARDED, user, approver, task.title, GIVEN, row.id)]
    if ledger_on:
        assert ledger(user) == [("award", GIVEN, "legacy", f"kal:{row.id}", row.id)]
        assert balanced(user)
    else:
        assert ledger(user) == []


def test_add_karma_to_several_users(ledger_on, task, approver, notified):
    users = [learner(), learner(karma=0)]

    assert add_karma(users, task.hashtag, approver, GIVEN) is True

    [first], [second] = rows(users[0], task), rows(users[1], task)
    assert written(first) == (GIVEN, True, True, approver, approver, users[0], users[0], "none", "none", "none")
    assert [marks(first.id)[0], marks(second.id)[0]] == ["legacy", "legacy"]
    assert [wallet(users[0]), wallet(users[1])] == [START + GIVEN, GIVEN]
    assert notified == [
        (NotificationType.KARMA_AWARDED, users[0], approver, task.title, GIVEN, first.id),
        (NotificationType.KARMA_AWARDED, users[1], approver, task.title, GIVEN, second.id),
    ]
    if ledger_on:
        assert ledger(users[0]) == [("award", GIVEN, "legacy", f"kal:{first.id}", first.id)]
        assert ledger(users[1]) == [("award", GIVEN, "legacy", f"kal:{second.id}", second.id)]
        assert balanced(*users)
    else:
        assert ledger(users[0]) == ledger(users[1]) == []


@pytest.mark.parametrize("given", [None, 0])
def test_add_karma_without_an_amount_gives_the_task_s_karma(ledger_on, task, approver, notified, given):
    user = learner()

    add_karma(user, task.hashtag, approver, given)
    add_karma([user], task.hashtag, approver, given)

    assert [row.karma for row in rows(user, task)] == [TASK_KARMA, TASK_KARMA]
    assert wallet(user) == START + 2 * TASK_KARMA
    assert [sent[4] for sent in notified] == [TASK_KARMA, TASK_KARMA]
    assert balanced(user) is ledger_on


def test_add_karma_refuses_an_unknown_task_approver_or_user(ledger_on, task, approver, notified):
    user = learner()
    stranger = str(uuid.uuid4())

    assert add_karma(user, "#no-such-task", approver, GIVEN) is False
    assert add_karma(user, task.hashtag, stranger, GIVEN) is False
    assert add_karma(stranger, task.hashtag, approver, GIVEN) is False
    assert add_karma([user, stranger], task.hashtag, approver, GIVEN) is False

    assert rows(user, task) == []
    assert wallet(user) == START
    assert ledger(user) == []
    assert notified == []


def test_add_karma_to_several_users_skips_the_wallet_of_a_user_without_one(ledger_on, task, approver, notified):
    user, walletless = learner(), str(factories.UserFactory().id)

    assert add_karma([user, walletless], task.hashtag, approver, GIVEN) is True

    assert [len(rows(user, task)), len(rows(walletless, task))] == [1, 1]
    assert not Wallet.objects.filter(user_id=walletless).exists()
    assert not LedgerEntryRow.objects.filter(user_id=walletless).exists()
    assert wallet(user) == START + GIVEN
    assert len(notified) == 2


def test_add_karma_to_one_user_without_a_wallet_fails_as_it_did_before_and_leaves_no_row(
    ledger_on, task, approver, notified
):
    walletless = str(factories.UserFactory().id)

    with pytest.raises(AttributeError):
        add_karma(walletless, task.hashtag, approver, GIVEN)

    assert rows(walletless, task) == []  # it used to leave the row behind, with no karma credited
    assert not LedgerEntryRow.objects.filter(user_id=walletless).exists()
    assert notified == []


@pytest.mark.parametrize("several", [False, True], ids=["one user", "several users"])
def test_add_karma_writes_nothing_when_the_ledger_step_fails(ledger_on, task, approver, notified, monkeypatch, several):
    user = learner()

    def fails(row_ids, *, reason=None):
        raise RuntimeError("lock wait timeout")

    monkeypatch.setattr(karma_utils, "record_legacy_awards", fails)
    with pytest.raises(RuntimeError):
        add_karma([user] if several else user, task.hashtag, approver, GIVEN)

    assert rows(user, task) == []
    assert wallet(user) == START
    assert notified == []


def test_add_karma_to_one_user_locks_the_wallet_it_saves(task, approver, notified):
    set_ledger_writes(False)
    user = learner()

    with CaptureQueriesContext(connection) as queries:
        add_karma(user, task.hashtag, approver, GIVEN)

    sql = [q["sql"] for q in queries.captured_queries]
    save = next(i for i, text in enumerate(sql) if text.startswith("UPDATE `wallet`"))
    read = max(i for i, text in enumerate(sql[:save]) if text.startswith("SELECT") and "FROM `wallet`" in text)
    assert sql[read].endswith("FOR UPDATE")


def test_with_the_flag_on_each_award_is_one_ledger_entry():
    set_ledger_writes(True)
    task = factories.TaskListFactory(karma=TASK_KARMA)
    approver = str(factories.UserFactory().id)
    users = [learner() for _ in range(3)]

    add_karma(users, task.hashtag, approver, GIVEN)
    for user in users:
        add_karma(user, task.hashtag, approver)

    for user in users:
        assert [entry[:2] for entry in ledger(user)] == [("award", GIVEN), ("award", TASK_KARMA)]
        assert wallet(user) == START + GIVEN + TASK_KARMA
    assert balanced(*users)


# remove_karma


def test_remove_karma_from_a_user_with_the_award(ledger_on, task, approver, notified):
    user, remover = learner(), str(factories.UserFactory().id)
    add_karma(user, task.hashtag, approver, GIVEN)
    [row] = rows(user, task)
    notified.clear()

    assert remove_karma(user, task.hashtag, GIVEN, removed_by=remover) is True

    assert rows(user, task) == []
    assert wallet(user) == START
    assert notified == [(NotificationType.KARMA_REMOVED, user, remover, task.title, GIVEN, row.id)]
    if ledger_on:
        assert [entry[:2] for entry in ledger(user)] == [("award", GIVEN), ("reversal", -GIVEN)]
        assert balanced(user)
    else:
        assert ledger(user) == []


def test_remove_karma_removes_only_the_latest_award(ledger_on, task, approver, notified):
    user = learner()
    add_karma(user, task.hashtag, approver, GIVEN)
    add_karma(user, task.hashtag, approver, GIVEN)
    first, latest = rows(user, task)
    KarmaActivityLog.objects.filter(id=first.id).update(created_at=latest.created_at.replace(year=2024))
    notified.clear()

    remove_karma(user, task.hashtag, GIVEN, removed_by=user)

    assert [row.id for row in rows(user, task)] == [first.id]
    assert wallet(user) == START + GIVEN
    assert [sent[5] for sent in notified] == [latest.id]
    assert balanced(user) is ledger_on


def test_remove_karma_leaves_a_user_without_the_award_alone(ledger_on, task, approver, notified):
    awarded, never = learner(), learner()
    add_karma(awarded, task.hashtag, approver, GIVEN)
    notified.clear()

    assert remove_karma([awarded, never], task.hashtag, GIVEN, removed_by=awarded) is True
    assert remove_karma(awarded, task.hashtag, GIVEN, removed_by=awarded) is True  # nothing left to remove

    assert [wallet(awarded), wallet(never)] == [START, START]
    assert len(notified) == 1
    assert ledger(never) == []


def test_remove_karma_refuses_an_unknown_task_or_user(ledger_on, task, approver, notified):
    user = learner()
    add_karma(user, task.hashtag, approver, GIVEN)
    notified.clear()

    assert remove_karma(user, "#no-such-task", GIVEN) is False
    assert remove_karma([user, str(uuid.uuid4())], task.hashtag, GIVEN) is False

    assert len(rows(user, task)) == 1
    assert wallet(user) == START + GIVEN
    assert notified == []


def test_remove_karma_takes_back_what_the_ledger_gave_and_debits_the_amount_given_otherwise(
    ledger_on, task, approver, notified
):
    # Callers pass the same constant to add and remove. When they don't, the ledger reverses the
    # award it holds, and the legacy debit takes the amount given, as it always did.
    user = learner()
    add_karma(user, task.hashtag, approver, GIVEN)

    remove_karma(user, task.hashtag, 5, removed_by=user)

    assert wallet(user) == (START if ledger_on else START + GIVEN - 5)


# The flag changing between an award and its removal


def test_an_award_the_ledger_made_is_reversed_after_the_flag_is_turned_off(task, approver, notified):
    set_ledger_writes(True)
    user = learner()
    add_karma(user, task.hashtag, approver, GIVEN)
    set_ledger_writes(False)

    remove_karma(user, task.hashtag, GIVEN, removed_by=user)

    assert wallet(user) == START
    assert [entry[:2] for entry in ledger(user)] == [("award", GIVEN), ("reversal", -GIVEN)]
    assert balanced(user)


def test_an_award_made_before_the_flag_was_on_is_debited_the_legacy_way(task, approver, notified):
    set_ledger_writes(False)
    user = learner()
    add_karma(user, task.hashtag, approver, GIVEN)
    set_ledger_writes(True)

    remove_karma(user, task.hashtag, GIVEN, removed_by=user)

    assert wallet(user) == START
    assert ledger(user) == []


def test_an_award_an_admin_reversed_is_not_taken_back_twice(task, approver, notified):
    set_ledger_writes(True)
    user = learner()
    add_karma(user, task.hashtag, approver, GIVEN)
    [(_, _, _, key, _)] = ledger(user)
    award = LedgerEntryRow.objects.get(source="legacy", source_ref=key)
    public.reverse_award(principal=holding(ADMINS), entry_id=award.entry_uuid, reason="Wrong meeting")

    remove_karma(user, task.hashtag, GIVEN, removed_by=user)

    assert rows(user, task) == []
    assert wallet(user) == START
    assert [entry[:2] for entry in ledger(user)] == [("award", GIVEN), ("reversal", -GIVEN)]
    assert balanced(user)


def test_a_partial_rollout_moves_each_wallet_once_on_its_own_path(task, approver, notified):
    flags.set_flag(LEDGER_WRITES, 50, reason="issue 0095 test", actor=settings.SYSTEM_ADMIN_ID)
    state.delete(flags.SNAPSHOT_KEY)
    users = [learner() for _ in range(12)]
    inside = [user for user in users if flags.is_on(LEDGER_WRITES, user_id=user)]
    assert 0 < len(inside) < len(users)

    add_karma(users, task.hashtag, approver, GIVEN)
    assert [wallet(user) for user in users] == [START + GIVEN] * len(users)
    remove_karma(users, task.hashtag, GIVEN, removed_by=approver)

    assert [wallet(user) for user in users] == [START] * len(users)
    for user in users:
        on_ledger = [entry[:2] for entry in ledger(user)]
        assert on_ledger == ([("award", GIVEN), ("reversal", -GIVEN)] if user in inside else [])
    assert balanced(*inside)
