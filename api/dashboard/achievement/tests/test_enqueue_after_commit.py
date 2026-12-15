"""The achievement tasks are sent with safe_enqueue (issue 0070): after the event commits, never
for a rollback, and with the arguments the task always took."""

from django.db import transaction
from django.test import override_settings
from rest_framework.test import APIRequestFactory

from api.dashboard.achievement.achievement_events import AchievementEventProducer, EventType
from api.dashboard.achievement.achievement_views import BulkClaimTaskAchievementAPIView
from db.achievement import AchievementEvent
from mu_celery.achievement_tasks import bulk_check_and_issue_achievements, process_achievement_event
from utils.tests.sent_tasks import Sent, sent_tasks
from utils.tests.unmanaged_db import UnmanagedDbTestCase, make_user


class EmitTests(UnmanagedDbTestCase):
    MODELS = [AchievementEvent]

    def setUp(self):
        super().setUp()
        make_user("u1")

    def emit(self):
        return AchievementEventProducer.emit(EventType.STREAK_MILESTONE, "u1", {"streak_count": 7})

    def test_the_event_is_sent_for_processing_once_it_commits(self):
        with sent_tasks() as sent:
            self.emit()

        event = AchievementEvent.objects.get()
        self.assertEqual(sent, [Sent(process_achievement_event.name, [event.id], {}, False)])

    def test_nothing_is_sent_when_the_callers_transaction_rolls_back(self):
        with sent_tasks() as sent, self.assertRaises(RuntimeError), transaction.atomic():
            self.emit()
            raise RuntimeError("the caller failed")

        self.assertEqual(sent, [])
        self.assertFalse(AchievementEvent.objects.exists())


@override_settings(BACKEND_API_KEY="test-key")
def test_the_bulk_claim_job_is_sent_with_the_dates_asked_for():
    request = APIRequestFactory().post(
        "/x", {"date_from": "2026-12-01", "date_to": "2026-12-02"}, format="json", HTTP_API_KEY="test-key"
    )
    with sent_tasks() as sent:
        response = BulkClaimTaskAchievementAPIView.as_view()(request)

    assert response.status_code == 200 and response.data["hasError"] is False
    assert sent == [
        Sent(
            bulk_check_and_issue_achievements.name,
            [],
            {"date_from_str": "2026-12-01", "date_to_str": "2026-12-02", "performed_by_id": None},
            False,
        )
    ]
