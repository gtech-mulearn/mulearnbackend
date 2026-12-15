"""Property tests for the ledger rules (issue 0083).

Hypothesis runs random sequences of record, peer_approve, approve, reject, reverse, penalize and
adjust against an in-memory ledger. The ledger is built only from the domain functions, the way
the commands (issues 0084-0086) use them: decide with the domain, key with keys, take the amount
from ledger, then append. Every operation is also run twice in a row, and the second run must
change nothing. After every step the invariants below are checked.

ADR-004 says both that karma goes below zero only through penalties and that reversals are never
refused because of the balance. These conflict once a reversal cancels an award or a positive
adjustment that a negative adjustment or a penalty has already spent: the reversal then takes the
balance below zero. The refinement is the later and more specific rule, so the invariant here is
that awards and adjustments never take a balance below zero, and only penalties and reversals do.
"""

from collections import Counter
from dataclasses import dataclass

from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from building_blocks.errors import DomainError
from modules.contributions.domain import keys, ledger, submission
from modules.contributions.domain.ledger import EntryType
from modules.contributions.domain.submission import Status

USERS = ("u1", "u2", "u3")
SOURCE = "app"
# Few references, users and amounts, so replays, self-decisions and spent balances come up often.
REFS = tuple(f"{SOURCE}:{n}" for n in range(4))
users = st.sampled_from(USERS)
refs = st.sampled_from(REFS)
amounts = st.integers(min_value=1, max_value=300)


def nonzero(balances: Counter) -> dict[str, int]:
    return {user_id: amount for user_id, amount in balances.items() if amount != 0}


@dataclass
class Entry:
    id: int
    user_id: str
    entry_type: EntryType
    amount: int
    source: str
    key: str
    created_by: str
    balance_after: int
    submission: str | None = None
    reverses: int | None = None


@dataclass
class Submission:
    owner: str
    karma: int
    status: Status = Status.SUBMITTED
    generation: int = 0


class Ledger:
    """What the commands keep in the database: submissions, entries and wallets."""

    def __init__(self):
        self.submissions: dict[str, Submission] = {}
        self.entries: list[Entry] = []
        self.balances: Counter[str] = Counter()

    def snapshot(self):
        # Entries are only ever appended, so their count stands for them.
        subs = {ref: (sub.owner, sub.karma, sub.status, sub.generation) for ref, sub in self.submissions.items()}
        return len(self.entries), subs, dict(self.balances)  # every balance, negative ones too

    def _has(self, source: str, key: str) -> bool:
        return any((entry.source, entry.key) == (source, key) for entry in self.entries)

    def _append(self, *, user_id, entry_type, amount, source, key, created_by, **links) -> None:
        # UNIQUE(source, source_ref) would refuse a duplicate; the domain must never ask for one.
        assert not self._has(source, key), f"two entries keyed {source}/{key}"
        self.balances[user_id] += amount
        self.entries.append(
            Entry(
                id=len(self.entries) + 1,
                user_id=user_id,
                entry_type=entry_type,
                amount=amount,
                source=source,
                key=key,
                created_by=created_by,
                balance_after=self.balances[user_id],
                **links,
            )
        )

    # The commands. Each decides everything before it writes, so a DomainError changes nothing.

    def record(self, owner: str, ref: str, karma: int) -> None:
        keys.check_submission_ref(SOURCE, ref)
        self.submissions.setdefault(ref, Submission(owner=owner, karma=karma))  # a replay keeps the first

    def peer_approve(self, actor: str, ref: str) -> None:
        sub = self.submissions[ref]
        decision = submission.peer_approve(
            state=sub.status, generation=sub.generation, approver_id=actor, owner_id=sub.owner
        )
        sub.status = decision.status

    def appraise(self, actor: str, ref: str, expected: int, approve: bool) -> None:
        sub = self.submissions[ref]
        decide = submission.approve if approve else submission.reject
        decision = decide(
            state=sub.status,
            generation=sub.generation,
            expected_generation=expected,
            appraiser_id=actor,
            owner_id=sub.owner,
        )
        if decision.changed and decision.status is Status.APPROVED:
            # A delayed approval never re-awards: an award is always the generation it was asked for.
            assert decision.generation == expected, f"asked to approve {expected}, awarded {decision.generation}"
            self._append(
                user_id=sub.owner,
                entry_type=EntryType.AWARD,
                amount=ledger.award_amount(sub.karma),
                source=SOURCE,
                key=keys.award_key(ref, decision.generation),
                created_by=actor,
                submission=ref,
            )
        sub.status, sub.generation = decision.status, decision.generation

    def reverse(self, actor: str, entry_id: int) -> None:
        entry = self.entries[entry_id - 1]
        already = any(other.reverses == entry.id for other in self.entries)
        amount = ledger.reversal_amount(entry_type=entry.entry_type, amount=entry.amount, already_reversed=already)
        decision = None
        if entry.submission is not None:
            sub = self.submissions[entry.submission]
            decision = submission.reverse(
                state=sub.status,
                generation=sub.generation,
                entry_generation=keys.generation_of(entry.key, entry.submission),
            )
        self._append(
            user_id=entry.user_id,
            entry_type=EntryType.REVERSAL,
            amount=amount,
            source=entry.source,
            key=keys.reversal_key(entry.id),
            created_by=actor,
            reverses=entry.id,
        )
        if decision is not None:
            sub.status, sub.generation = decision.status, decision.generation

    def penalize(self, actor: str, user_id: str, amount: int, ref: str) -> None:
        key = keys.direct_key("penalty", ref.replace(":", "-"))
        if self._has("moderation", key):  # a replay returns the existing entry
            return
        self._append(
            user_id=user_id,
            entry_type=EntryType.PENALTY,
            amount=ledger.penalty_amount(amount),
            source="moderation",
            key=key,
            created_by=actor,
        )

    def adjust(self, actor: str, user_id: str, delta: int, ref: str) -> None:
        key = keys.direct_key("adjust", ref.replace(":", "-"))
        if self._has("admin", key):  # a replay returns the existing entry
            return
        self._append(
            user_id=user_id,
            entry_type=EntryType.ADJUSTMENT,
            amount=ledger.adjustment_amount(balance=self.balances[user_id], delta=delta),
            source="admin",
            key=key,
            created_by=actor,
        )


class LedgerRules(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.ledger = Ledger()
        self.next_ref = 0

    def twice(self, operation, *args) -> None:
        """Run an operation, then replay it: the replay must change nothing."""
        for attempt in range(2):
            if attempt:
                before = self.ledger.snapshot()
            try:
                operation(*args)
            except DomainError:
                pass
            if attempt:
                assert self.ledger.snapshot() == before, f"replaying {operation.__name__}{args} changed the ledger"

    def fresh_ref(self) -> str:
        self.next_ref += 1
        return f"op:{self.next_ref}"

    @rule(owner=users, ref=refs, karma=amounts)
    def record(self, owner, ref, karma):
        self.twice(self.ledger.record, owner, ref, karma)

    @rule(actor=users, ref=refs)
    def peer_approve(self, actor, ref):
        if ref in self.ledger.submissions:
            self.twice(self.ledger.peer_approve, actor, ref)

    # Mostly the next generation, as an up-to-date appraiser names; sometimes a stale or future one.
    @rule(actor=users, ref=refs, offset=st.sampled_from((1, 1, 1, 0, -1, 2)), approve=st.booleans())
    def appraise(self, actor, ref, offset, approve):
        if ref in self.ledger.submissions:
            expected = max(1, self.ledger.submissions[ref].generation + offset)
            self.twice(self.ledger.appraise, actor, ref, expected, approve)

    # Half the time a live award, which most entries (penalties, adjustments) are not.
    @rule(actor=users, pick=st.integers(min_value=0), live_award=st.booleans())
    def reverse(self, actor, pick, live_award):
        entries = self.ledger.entries
        if live_award:
            reversed_ids = {entry.reverses for entry in entries if entry.reverses}
            entries = [e for e in entries if e.entry_type is EntryType.AWARD and e.id not in reversed_ids]
        if entries:
            self.twice(self.ledger.reverse, actor, entries[pick % len(entries)].id)

    @rule(actor=users, user_id=users, amount=amounts, replay_earlier=st.booleans())
    def penalize(self, actor, user_id, amount, replay_earlier):
        ref = "op:1" if replay_earlier else self.fresh_ref()
        self.twice(self.ledger.penalize, actor, user_id, amount, ref)

    @rule(actor=users, user_id=users, delta=st.integers(min_value=-400, max_value=400), replay_earlier=st.booleans())
    def adjust(self, actor, user_id, delta, replay_earlier):
        ref = "op:1" if replay_earlier else self.fresh_ref()
        self.twice(self.ledger.adjust, actor, user_id, delta, ref)

    @invariant()
    def the_balance_equals_the_sum_of_entries(self):
        sums = Counter()
        for entry in self.ledger.entries:
            sums[entry.user_id] += entry.amount
        # Not Counter's unary +, which drops negative balances as well as zeros.
        assert nonzero(sums) == nonzero(self.ledger.balances)

    @invariant()
    def no_two_entries_share_a_key(self):
        counts = Counter((entry.source, entry.key) for entry in self.ledger.entries)
        assert max(counts.values(), default=1) == 1

    @invariant()
    def a_reversal_cancels_one_award_or_adjustment_once(self):
        reversals = [entry for entry in self.ledger.entries if entry.entry_type is EntryType.REVERSAL]
        assert len({entry.reverses for entry in reversals}) == len(reversals)
        for reversal in reversals:
            original = self.ledger.entries[reversal.reverses - 1]
            assert original.entry_type in (EntryType.AWARD, EntryType.ADJUSTMENT)
            assert reversal.amount == -original.amount

    @invariant()
    def only_penalties_and_reversals_take_a_balance_below_zero(self):
        for entry in self.ledger.entries:
            if entry.entry_type in (EntryType.PENALTY, EntryType.REVERSAL):
                continue
            assert entry.amount > 0 or entry.balance_after >= 0, entry
            if entry.entry_type is EntryType.ADJUSTMENT and entry.amount < 0:
                assert entry.balance_after >= 0, f"a negative adjustment went below zero: {entry}"
            if entry.entry_type is EntryType.AWARD:
                assert entry.amount > 0, entry

    @invariant()
    def a_submission_holds_one_live_award_at_most_and_never_its_owners(self):
        reversed_ids = {entry.reverses for entry in self.ledger.entries if entry.reverses}
        for ref, sub in self.ledger.submissions.items():
            awards = [entry for entry in self.ledger.entries if entry.submission == ref]
            live = [award for award in awards if award.id not in reversed_ids]
            assert len(awards) == sub.generation
            assert [keys.generation_of(award.key, ref) for award in awards] == list(range(1, sub.generation + 1))
            assert len(live) == (1 if sub.status is Status.APPROVED else 0), (sub, awards)
            assert all(award.created_by != sub.owner for award in awards)


LedgerRules.TestCase.settings = settings(
    max_examples=2000,
    stateful_step_count=30,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
test_the_ledger_rules_hold_for_any_sequence = LedgerRules.TestCase
