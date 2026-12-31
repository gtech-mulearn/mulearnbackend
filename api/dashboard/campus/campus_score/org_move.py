"""Moves a college's campus score data when the college is merged into, or
transferred to, another one. Call inside that transaction, before the old
college is deleted."""
import pytz
from django.db import transaction
from django.db.models import F

from db.campus_submission import CampusMonthlyKarma, CampusPointsLedger, CampusSubmission
from db.events import Event
from db.impact_project import ImpactProject
from db.learning_circle import LearningCircle

from .cache import clear_leaderboard_cache, clear_overall_leaderboard_cache

IST = pytz.timezone("Asia/Kolkata")


def _move_monthly_karma(from_org, to_org):
    """Add the months up: (org, year, month) is unique, so rows can't just be
    pointed at the new college. Returns the months moved."""
    months = set()
    for row in CampusMonthlyKarma.objects.filter(org=from_org):
        months.add((row.year, row.month))
        merged = CampusMonthlyKarma.objects.filter(org=to_org, year=row.year, month=row.month).update(
            student_karma=F("student_karma") + row.student_karma,
        )
        if merged:
            row.delete()
        else:
            row.org = to_org
            row.save(update_fields=["org", "updated_at"])
    return months


def move_campus_score_data(from_org, to_org):
    submissions = CampusSubmission.objects.filter(org=from_org)
    # The circles and events those submissions claim go with them: submit checks
    # that they belong to the campus, and a claimed meeting can't be deleted.
    programs = submissions.filter(campus_program__isnull=False)
    circle_ids = list(
        programs.filter(campus_program__circle_meeting__isnull=False)
        .values_list("campus_program__circle_meeting__circle_id", flat=True)
    )
    event_ids = list(
        programs.filter(campus_program__event__isnull=False).values_list("campus_program__event_id", flat=True)
    )
    LearningCircle.objects.filter(id__in=circle_ids, org=from_org).update(org=to_org)
    Event.objects.filter(id__in=event_ids, organiser_org=from_org).update(organiser_org=to_org)
    Event.objects.filter(id__in=event_ids, scope_org=from_org).update(scope_org=to_org)

    ledger = CampusPointsLedger.objects.filter(org=from_org)
    months = {
        (day.year, day.month)
        for day in (moment.astimezone(IST) for moment in ledger.values_list("created_at", flat=True))
    }
    ledger.update(org=to_org)
    ImpactProject.objects.filter(org=from_org).update(org=to_org)
    submissions.update(org=to_org)
    months |= _move_monthly_karma(from_org, to_org)

    def clear_boards():
        clear_overall_leaderboard_cache()
        for year, month in months:
            clear_leaderboard_cache(year, month)

    transaction.on_commit(clear_boards)
