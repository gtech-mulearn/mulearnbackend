"""How many learner Interest Groups a user may select, based on their level.

Kept in its own module (not utils/utils.py) because db/ imports utils.utils,
so importing db models there would be circular.
"""

DEFAULT_MAX_INTEREST_GROUPS = 3
HIGH_LEVEL_MAX_INTEREST_GROUPS = 6
HIGH_LEVEL_THRESHOLD = 5  # level_order from which the higher limit applies


def max_interest_groups_for_level(level_order):
    """Limit for a given level_order (None = user has no level yet)."""
    if level_order is not None and level_order >= HIGH_LEVEL_THRESHOLD:
        return HIGH_LEVEL_MAX_INTEREST_GROUPS
    return DEFAULT_MAX_INTEREST_GROUPS


def get_max_interest_groups(user_id):
    """Limit for a user, looked up with one small query."""
    from db.task import UserLvlLink

    level_order = (
        UserLvlLink.objects.filter(user_id=user_id)
        .values_list("level__level_order", flat=True)
        .first()
    )
    return max_interest_groups_for_level(level_order)
