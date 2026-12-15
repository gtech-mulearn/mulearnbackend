"""penalize and adjust against the MySQL schema (issue 0086).

Every test ends by checking that each wallet it made equals the sum of its ledger entries.
"""

import uuid

import pytest

from building_blocks import clock
from building_blocks.authz.core import IG_SCOPE, NotAllowed
from modules.contributions import public
from modules.contributions.contracts import EntryResult
from modules.contributions.data.models import LedgerEntryRow
from modules.contributions.domain.errors import (
    AdjustmentBelowZero,
    InvalidAmount,
    InvalidReason,
    InvalidSourceRef,
    NotReversible,
    SelfAdjustmentNotAllowed,
    SourceRefTaken,
    WalletMissing,
)
from modules.contributions.policies import ADMINS, APPRAISER, DISCORD_MODERATOR
from modules.contributions.tests.services.support import a_member, a_user, balance, entries, events, holding

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]


@pytest.fixture
def people(wallets):
    """A learner with 100 karma from a system award, a moderator and two admins."""
    learner = a_member().user_id
    wallets(learner)
    public.award_direct(source="voucher", source_ref=f"voucher:{uuid.uuid4()}", user_id=learner, amount=100)
    return {
        "learner": learner,
        "moderator": holding(DISCORD_MODERATOR),
        "admin": holding(ADMINS),
        "other_admin": holding(ADMINS),
    }


def penalize(people, amount=30, *, key="discord:1187423351283728434:p", user_id=None, principal=None, reason="Spam"):
    return public.penalize(
        principal=principal or people["moderator"],
        user_id=user_id or people["learner"],
        amount=amount,
        reason=reason,
        source_ref=key,
    )


def adjust(people, delta, *, key=None, user_id=None, principal=None, reason="Correction"):
    return public.adjust(
        principal=principal or people["admin"],
        user_id=user_id or people["learner"],
        delta=delta,
        reason=reason,
        source_ref=key or f"admin:{uuid.uuid4()}",
    )


def the_entry(result):
    return LedgerEntryRow.objects.get(entry_uuid=result.entry_id)


# penalize


def test_a_moderator_penalizes_a_member(people):
    learner, moderator = people["learner"], people["moderator"].user_id

    result = penalize(people, reason="  Spam in #general  ")

    entry = the_entry(result)
    assert result == EntryResult(entry.entry_uuid, -30, created=True)
    assert (entry.entry_type, entry.amount, entry.source, entry.source_ref) == (
        "penalty",
        -30,
        "penalty",
        "discord:1187423351283728434:p",
    )
    assert (entry.reason, entry.created_by, entry.submission_id, entry.org_id, entry.ig_id) == (
        "Spam in #general",
        moderator,
        None,
        None,
        None,
    )
    assert entry.period == clock.period_key(clock.now())
    assert balance(learner) == 70
    [(event_type, envelope)] = events(f"karma_entry:{entry.entry_uuid}")
    assert event_type == "contributions.karma_penalized"
    assert envelope["data"] == {
        "user_id": learner,
        "amount": -30,
        "entry_id": entry.entry_uuid,
        "period": entry.period,
        "org_id": None,
        "ig_id": None,
    }


def test_an_admin_penalizes_too(people):
    result = penalize(people, principal=people["admin"])

    assert the_entry(result).created_by == people["admin"].user_id


def test_a_penalty_may_take_the_balance_below_zero(people):
    penalize(people, amount=150)

    assert balance(people["learner"]) == -50


def test_a_replayed_penalty_returns_its_entry_and_writes_nothing(people, wallets):
    first = penalize(people)

    again = penalize(people)

    assert again == EntryResult(first.entry_id, -30, created=False)
    assert balance(people["learner"]) == 70
    assert len(events(f"karma_entry:{first.entry_id}")) == 1
    other = a_user()
    wallets(other)
    for different in ({"amount": 31}, {"user_id": other}):
        with pytest.raises(SourceRefTaken):
            penalize(people, **different)


def test_only_moderators_and_admins_penalize(people):
    for principal in (holding(APPRAISER), a_member(), holding(DISCORD_MODERATOR, IG_SCOPE, str(uuid.uuid4()))):
        with pytest.raises(NotAllowed):
            penalize(people, principal=principal)

    assert balance(people["learner"]) == 100


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"amount": 0}, InvalidAmount),
        ({"amount": -30}, InvalidAmount),
        ({"reason": "  "}, InvalidReason),
        ({"reason": None}, InvalidReason),
        ({"key": "1187423351283728434"}, InvalidSourceRef),
        ({"key": "reversal:1"}, InvalidSourceRef),
        ({"key": "discord:1#2"}, InvalidSourceRef),
    ],
)
def test_a_penalty_needs_an_amount_a_reason_and_a_key(people, change, error):
    with pytest.raises(error):
        penalize(people, **change)

    assert balance(people["learner"]) == 100


def test_a_penalty_is_never_reversed(people):
    result = penalize(people)

    with pytest.raises(NotReversible):
        public.reverse_award(principal=people["admin"], entry_id=result.entry_id, reason="Wrong member")


def test_a_penalty_needs_the_members_wallet(people):
    with pytest.raises(WalletMissing):
        penalize(people, user_id=a_user())


# adjust


def test_an_admin_adjusts_a_balance_up_and_down(people):
    learner, admin = people["learner"], people["admin"].user_id

    up = adjust(people, 50, key="admin:r-1")
    down = adjust(people, -20, reason=" Double award ")

    assert (up.amount, down.amount, balance(learner)) == (50, -20, 130)
    entry = the_entry(down)
    assert (entry.entry_type, entry.source, entry.reason, entry.created_by) == (
        "adjustment",
        "adjustment",
        "Double award",
        admin,
    )
    assert the_entry(up).source_ref == "admin:r-1"
    [(event_type, envelope)] = events(f"karma_entry:{down.entry_id}")
    assert event_type == "contributions.karma_adjusted"
    assert envelope["data"]["amount"] == -20


def test_an_adjustment_never_takes_the_balance_below_zero(people):
    with pytest.raises(AdjustmentBelowZero):
        adjust(people, -101)
    adjust(people, -100)

    assert balance(people["learner"]) == 0


def test_an_adjustment_to_zero_is_replayed_not_refused(people):
    # The replay is answered before the balance rule: the balance it would check is already 0.
    first = adjust(people, -100, key="admin:r-2")

    again = adjust(people, -100, key="admin:r-2")

    assert again == EntryResult(first.entry_id, -100, created=False)
    assert balance(people["learner"]) == 0


def test_nobody_adjusts_their_own_balance(people, wallets):
    admin = people["admin"]
    wallets(admin.user_id)

    with pytest.raises(SelfAdjustmentNotAllowed):
        adjust(people, 500, user_id=admin.user_id)

    assert balance(admin.user_id) == 0


def respelled(user_id, how):
    """Another spelling of ``user_id`` that wallet.user_id's collation (ai_ci) matches."""
    if how == "upper":
        return user_id.upper()
    accented = user_id.translate(str.maketrans({"a": "á", "c": "ç", "e": "é"}))
    return accented if accented != user_id else user_id.upper()


@pytest.mark.parametrize("how", ["upper", "accents"])
def test_no_spelling_of_ones_own_id_adjusts_it(people, wallets, how):
    admin = people["admin"]
    wallets(admin.user_id)

    with pytest.raises(SelfAdjustmentNotAllowed):
        adjust(people, 500, user_id=respelled(admin.user_id, how))

    assert balance(admin.user_id) == 0


@pytest.mark.parametrize("how", ["upper", "accents"])
def test_an_entry_is_stored_under_the_wallets_own_id(people, how):
    learner = people["learner"]

    result = penalize(people, user_id=respelled(learner, how))

    assert the_entry(result).user_id == learner
    assert penalize(people, user_id=learner) == EntryResult(result.entry_id, -30, created=False)


def test_only_an_admin_adjusts(people):
    for principal in (people["moderator"], holding(APPRAISER), holding(ADMINS, IG_SCOPE, str(uuid.uuid4()))):
        with pytest.raises(NotAllowed):
            adjust(people, 10, principal=principal)


@pytest.mark.parametrize("delta", [0, True, 2.5, None])
def test_an_adjustment_changes_the_balance_by_a_whole_amount(people, delta):
    with pytest.raises(InvalidAmount):
        adjust(people, delta)


def test_another_admin_reverses_an_adjustment(people, wallets):
    learner, admin = people["learner"], people["admin"]
    down = adjust(people, -30)

    public.reverse_award(principal=people["other_admin"], entry_id=down.entry_id, reason="Not a duplicate")

    assert balance(learner) == 100
    # An admin can't undo a cut to their own balance either: that would be adjusting it themselves.
    wallets(admin.user_id)
    public.award_direct(source="voucher", source_ref="voucher:admin", user_id=admin.user_id, amount=40)
    cut = adjust(people, -40, user_id=admin.user_id, principal=people["other_admin"])
    with pytest.raises(SelfAdjustmentNotAllowed):
        public.reverse_award(principal=admin, entry_id=cut.entry_id, reason="Mine")
    assert balance(admin.user_id) == 0


def test_a_key_is_one_per_kind_of_entry(people):
    # (source, source_ref) is the key: a penalty and an adjustment may share a caller's reference.
    penalize(people, key="admin:r-3")
    adjust(people, 30, key="admin:r-3")

    assert [entry.entry_type for entry in entries(people["learner"])] == ["award", "penalty", "adjustment"]
    assert balance(people["learner"]) == 100
