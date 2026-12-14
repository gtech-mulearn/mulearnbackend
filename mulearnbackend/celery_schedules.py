"""Choose which beat schedules a deployment registers (the BEAT_SCHEDULES setting).

A stopgap until schedules are enabled one at a time behind flags (ADR-042). This is
deployment configuration, not a feature switch.
"""
from django.core.exceptions import ImproperlyConfigured

KEYWORDS = ("all", "none")


def parse_selection(selection: str) -> list[str]:
    """The comma-separated items of ``selection``, in order.

    Spaces around items, empty items (a trailing comma) and repeats are dropped. Keywords are
    case-insensitive, so they come back in lower case; schedule names keep their case.
    """
    items = (item.strip() for item in (selection or "").split(","))
    return list(dict.fromkeys(item.lower() if item.lower() in KEYWORDS else item for item in items if item))


def _conflict(names: list[str]) -> str | None:
    """The error for a keyword combined with anything else, or None."""
    keywords = [name for name in names if name in KEYWORDS]
    if not keywords or len(names) == 1:
        return None
    if len(keywords) > 1:
        return f"BEAT_SCHEDULES: {' and '.join(keywords)} can't be used together; use one of them on its own."
    others = [name for name in names if name not in KEYWORDS]
    return f"BEAT_SCHEDULES: {keywords[0]} must be used on its own, not with {', '.join(others)}."


def select_schedules(schedule: dict, selection: str) -> dict:
    """Return a new dict with the entries of ``schedule`` that ``selection`` chooses.

    ``selection`` is ``all`` (also when unset, empty or only commas), ``none``, or a
    comma-separated list of schedule names (parse_selection). Keywords are case-insensitive
    and valid only on their own. Unknown names raise ImproperlyConfigured.
    """
    names = parse_selection(selection)
    conflict = _conflict(names)
    if conflict:
        raise ImproperlyConfigured(conflict)
    if not names or names == ["all"]:
        return dict(schedule)
    if names == ["none"]:
        return {}
    unknown = [n for n in names if n not in schedule]
    if unknown:
        raise ImproperlyConfigured(
            f"BEAT_SCHEDULES names unknown schedules: {', '.join(unknown)}. "
            f"Known schedules: {', '.join(sorted(schedule))}."
        )
    return {n: schedule[n] for n in names}
