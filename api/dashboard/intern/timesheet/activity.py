"""The Quest Log entry for a submitted daily timesheet."""
from utils.intern_karma import award_intern_karma
from utils.types import InternHashtag, InternKarmaSource


def log_daily_timesheet_activity(user_id: str, team_id=None):
    """
    Writes the #intern-daily-log row in intern_karma_activity_log so the
    submission appears in the intern's Quest Log. Karma is
    InternHashtag.DAILY_LOG_KARMA (currently 0); the wallet is only touched
    and a notification only sent when that is > 0.
    """
    award_intern_karma(
        user_id=user_id,
        karma=InternHashtag.DAILY_LOG_KARMA.value,
        source=InternKarmaSource.DAILY_LOG.value,
        hashtag=InternHashtag.DAILY_LOG_HASHTAG.value,
        actor_id=user_id,
        reason="Daily timesheet submitted",
        team_id=team_id,
    )
