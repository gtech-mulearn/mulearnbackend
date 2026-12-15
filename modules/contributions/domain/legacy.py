"""What a karma_activity_log row written before the ledger is as a submission (issue 0093).

Framework-free and pure: contributions_classify reads the legacy columns, asks here, and writes
the answer into source, source_ref, status and award_generation.

**Reference.** A row the Discord bot recorded is keyed by its message, "discord:<message id>".
Every other row is keyed by its own id, "legacy" / "kal:<id>", the key issue 0095's add_karma gives
the same rows in the ledger. task_message_id holds a message id only when it is a snowflake:
add_karma writes "none", learning circles write "AUTO_APPROVED", intern karma writes the intern
task's id and the bot's retired flagging karma wrote "fl-<message id>", and none of those is a message.

**Status.** The legacy flags are tri-state, and only TRUE is a decision:

- appraiser_approved TRUE with karma of 0 or more is ``approved``, the first award (generation 1);
- appraiser_approved TRUE with negative karma is the bot's negative-karma penalty, which it records
  as an appraisal. It awarded nothing, and the bot never reopens it, so it is ``rejected``;
- otherwise the row waits for an appraiser: ``peer_approved`` after a peer's approval, else
  ``submitted``. NULL and FALSE both wait. A peer's red flag sets peer_approved FALSE until it is
  taken off, and the moderators' dashboard counts appraiser_approved FALSE as pending.
"""

import re
from dataclasses import dataclass

from modules.contributions.domain.errors import InvalidSourceRef
from modules.contributions.domain.keys import MAX_SUBMISSION_REF_LENGTH, check_submission_ref, direct_key
from modules.contributions.domain.submission import Status

DISCORD = "discord"
LEGACY = "legacy"
LEGACY_KIND = "kal"

# A Discord id is a snowflake, a positive 64-bit integer: at most 20 digits, no leading zero.
_SNOWFLAKE = re.compile(r"[1-9][0-9]{0,19}")


@dataclass(frozen=True)
class Classification:
    source: str
    source_ref: str
    status: Status
    award_generation: int


def discord_message_id(task_message_id: str | None) -> str | None:
    """The Discord message a row was recorded from, or None if task_message_id isn't one."""
    if isinstance(task_message_id, str) and _SNOWFLAKE.fullmatch(task_message_id):
        return task_message_id
    return None


def reference(row_id: str, task_message_id: str | None) -> tuple[str, str]:
    """The row's (source, source_ref). Raises InvalidSourceRef if its id can't make a key."""
    message_id = discord_message_id(task_message_id)
    if message_id is not None:
        source_ref = f"{DISCORD}:{message_id}"
        check_submission_ref(DISCORD, source_ref)
        return DISCORD, source_ref
    source_ref = direct_key(LEGACY_KIND, row_id)
    if len(source_ref) > MAX_SUBMISSION_REF_LENGTH:  # a submission's reference leaves room for "#<n>"
        raise InvalidSourceRef(f"The source reference {source_ref!r} is longer than {MAX_SUBMISSION_REF_LENGTH}.")
    return LEGACY, source_ref


def status(*, peer_approved: bool | None, appraiser_approved: bool | None, karma: int) -> Status:
    """The row's state, from its legacy flags and karma."""
    if appraiser_approved is True:
        return Status.REJECTED if karma < 0 else Status.APPROVED
    if peer_approved is True:
        return Status.PEER_APPROVED
    return Status.SUBMITTED


def classify(
    *,
    row_id: str,
    task_message_id: str | None,
    peer_approved: bool | None,
    appraiser_approved: bool | None,
    karma: int,
) -> Classification:
    """The row as a submission. Raises InvalidSourceRef if no key can be made for it."""
    source, source_ref = reference(row_id, task_message_id)
    state = status(peer_approved=peer_approved, appraiser_approved=appraiser_approved, karma=karma)
    return Classification(source, source_ref, state, 1 if state is Status.APPROVED else 0)
