"""Ledger keys (ADR-004): what makes each karma change happen once.

karma_ledger_entry is UNIQUE on (source, source_ref), and both columns are ASCII with a binary
collation, so keys never fold case or accents. Every key comes from this module:

- a submission's first award reuses its channel reference, for example
  "discord:<message id>:<task id>"; a re-award after a reversal is the next generation,
  "<reference>#<n>";
- a reversal is "reversal:<entry_id>", so an entry is reversed at most once;
- a system award with no submission is "<kind>:<ref>", for example "kal:<id>" or "lc:<kind>:<id>".

Keys are never per actor, so two appraisers approving one submission make one award.
"""

import re

from modules.contributions.domain.errors import InvalidSourceRef

MAX_SOURCE_LENGTH = 32  # karma_ledger_entry.source
MAX_KEY_LENGTH = 191  # karma_ledger_entry.source_ref
# A submission's reference leaves room for its re-award suffix, "#" and up to ten digits.
MAX_SUBMISSION_REF_LENGTH = MAX_KEY_LENGTH - 11

REVERSAL_PREFIX = "reversal"
DISCORD = "discord"
# A source or a system key's kind: lowercase letters, digits and underscores.
_WORD = re.compile(r"[a-z][a-z0-9_]*")
# Printable ASCII without spaces. "#" is reserved for the generation suffix and ":" separates parts.
_PART = re.compile(r"[!-~]+")
# A Discord id is a snowflake, a positive 64-bit integer: at most 20 digits, no leading zero.
_SNOWFLAKE = re.compile(r"[1-9][0-9]{0,19}")


def _invalid(why: str) -> InvalidSourceRef:
    return InvalidSourceRef(f"The source reference isn't valid: {why}.")


def check_source(source: str) -> None:
    """A channel or system source: lowercase letters, digits and underscores, at most 32."""
    if not (isinstance(source, str) and _WORD.fullmatch(source) and len(source) <= MAX_SOURCE_LENGTH):
        raise _invalid(f"the source {source!r} must be lowercase letters, digits and underscores")


def check_submission_ref(source: str, source_ref: str) -> None:
    """A submission's channel reference: "<source>:<id>", printable ASCII, no "#".

    The source prefix keeps one channel's references apart from reversal and system keys, and the
    missing "#" keeps a reference from looking like another submission's re-award ("<ref>#2").
    """
    check_source(source)
    if not isinstance(source_ref, str) or not _PART.fullmatch(source_ref):
        raise _invalid("it must be printable ASCII without spaces")
    if "#" in source_ref:
        raise _invalid('"#" is reserved for re-award generations')
    if len(source_ref) > MAX_SUBMISSION_REF_LENGTH:
        raise _invalid(f"it is longer than {MAX_SUBMISSION_REF_LENGTH} characters")
    prefix = f"{source}:"
    if not source_ref.startswith(prefix) or source_ref == prefix:
        raise _invalid(f'it must be "{prefix}<id>"')


def is_snowflake(value) -> bool:
    """True if ``value`` is a Discord id: digits only, at most 20, no leading zero."""
    return isinstance(value, str) and _SNOWFLAKE.fullmatch(value) is not None


def discord_ref(message_id: str, task_id: str) -> str:
    """A Discord submission's reference: "discord:<message id>:<task id>".

    One message can submit several tasks, which the bot calls a skip-level submission, so the
    message alone isn't a key: each task a message submits is a submission of its own (decision of
    2026-12-15)."""
    if not is_snowflake(message_id):
        raise _invalid(f"the Discord message id {message_id!r} isn't a snowflake")
    if not (isinstance(task_id, str) and _PART.fullmatch(task_id)) or "#" in task_id or ":" in task_id:
        raise _invalid(f'the task id {task_id!r} must be printable ASCII without spaces, "#" or ":"')
    source_ref = f"{DISCORD}:{message_id}:{task_id}"
    check_submission_ref(DISCORD, source_ref)
    return source_ref


def award_key(source_ref: str, generation: int) -> str:
    """The key of a submission's award at ``generation`` (1 for the first award)."""
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
        raise ValueError(f"An award generation is an int of at least 1, not {generation!r}.")
    if "#" in source_ref:
        raise _invalid('"#" is reserved for re-award generations')
    key = source_ref if generation == 1 else f"{source_ref}#{generation}"
    if len(key) > MAX_KEY_LENGTH:
        raise _invalid(f"the key for generation {generation} is longer than {MAX_KEY_LENGTH} characters")
    return key


def generation_of(key: str, source_ref: str) -> int:
    """The generation of an award ``key`` made from ``source_ref``: the inverse of award_key."""
    if key == source_ref:
        return 1
    base, _, suffix = key.rpartition("#")
    if base == source_ref and suffix.isascii() and suffix.isdigit() and not suffix.startswith("0"):
        generation = int(suffix)
        if generation >= 2:
            return generation
    raise ValueError(f"{key!r} isn't an award key of {source_ref!r}.")


def reversal_key(entry_id: int) -> str:
    """The key of the reversal of ledger entry ``entry_id``: at most one per entry."""
    if isinstance(entry_id, bool) or not isinstance(entry_id, int) or entry_id < 1:
        raise ValueError(f"A ledger entry id is an int of at least 1, not {entry_id!r}.")
    return f"{REVERSAL_PREFIX}:{entry_id}"


def direct_key(kind: str, *refs: str) -> str:
    """The key of a system award with no submission: direct_key("lc", "meeting", id) -> "lc:meeting:<id>"."""
    if not (isinstance(kind, str) and _WORD.fullmatch(kind)) or kind == REVERSAL_PREFIX:
        raise _invalid(f"the kind {kind!r} must be lowercase letters, digits and underscores, not {REVERSAL_PREFIX!r}")
    if not refs:
        raise _invalid("a direct key needs at least one reference")
    for ref in refs:
        if not (isinstance(ref, str) and _PART.fullmatch(ref)) or "#" in ref or ":" in ref:
            raise _invalid(f'{ref!r} must be printable ASCII without spaces, "#" or ":"')
    key = ":".join((kind, *refs))
    if len(key) > MAX_KEY_LENGTH:
        raise _invalid(f"it is longer than {MAX_KEY_LENGTH} characters")
    return key
