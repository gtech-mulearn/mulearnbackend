"""Keyset paging rules shared by this module's selectors (04-module-rules.md, API conventions)."""

from building_blocks.errors import ValidationFailed

MAX_PAGE = 100


def page_size(limit: int) -> int:
    """A page holds 1 to 100 rows. Views check ?limit= first, so anything else is a caller's bug."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE:
        raise ValueError(f"A page holds 1 to {MAX_PAGE} rows, not {limit!r}.")
    return limit


def invalid_cursor() -> ValidationFailed:
    """A cursor comes back from the client as it was sent, so an unknown one is the client's to fix."""
    return ValidationFailed("The cursor isn't valid. Start again from the first page.")
