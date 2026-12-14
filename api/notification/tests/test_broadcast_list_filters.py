"""broadcast/list/all/ search, status and source filters.
Run ONLY with the in-memory SQLite env (see api/push/tests/test_push_logic.py)."""
from datetime import timedelta

from django.utils import timezone

from api.notification.notification_view import BroadcastNotificationListAPI
from api.notification.serializers import BROADCAST_SOURCES, broadcast_source
from api.notification.tests.helpers import hit
from db.notification import BroadcastNotification
from db.user import DynamicRole, DynamicUser, Role, User, UserRoleLink
from utils.tests.unmanaged_db import UnmanagedDbTestCase, make_user

PATH = "/api/v1/notification/broadcast/list/all/"

# (title, notif_type, target_type, expires in hours: negative = expired)
ROWS = [
    ("Hackathon tonight", "ADMIN_BROADCAST", "global", 24),
    ("Old team note", None, "global", -24),
    ("Circle meets", "LC_MEETING_SOON", "campus", 24),
    ("Campus circle", None, "campus", 24),
    ("Event soon", "EVENT_STARTING", "event_interest", -1),
    ("IG project", None, "interest_group", 24),
    ("Karma landed", "KARMA_AWARDED", "global", 24),
    ("Odd old row", None, "zone", 24),
]


class BroadcastListFilterTests(UnmanagedDbTestCase):
    MODELS = [User, Role, UserRoleLink, DynamicRole, DynamicUser, BroadcastNotification]

    def setUp(self):
        super().setUp()
        make_user("a1", {"Admins": True})
        now = timezone.now()
        for i, (title, notif_type, target_type, hours) in enumerate(ROWS):
            BroadcastNotification.objects.create(
                title=title, description=f"Message {i}", notif_type=notif_type,
                target_type=target_type, created_by_id="a1",
                created_at=now - timedelta(minutes=i), expires_at=now + timedelta(hours=hours),
            )

    def titles(self, **params):
        r = hit(BroadcastNotificationListAPI, "get", PATH, "a1", ["Admins"],
                {"page": 1, "page_size": 50, **params})
        self.assertFalse(r.data["hasError"], r.data)
        body = r.data["response"]
        titles = [row["title"] for row in body["results"]]
        self.assertEqual(body["count"], len(titles))
        return titles

    def test_no_filter_lists_everything(self):
        self.assertEqual(len(self.titles()), len(ROWS))

    def test_search_matches_title_or_message_case_insensitively(self):
        self.assertEqual(self.titles(search="hackathon"), ["Hackathon tonight"])
        self.assertEqual(self.titles(search="message 2"), ["Circle meets"])

    def test_live_and_expired(self):
        self.assertEqual(set(self.titles(status="expired")), {"Old team note", "Event soon"})
        self.assertEqual(len(self.titles(status="live")), len(ROWS) - 2)

    def test_each_source_filter_matches_the_label_the_rows_carry(self):
        rows = list(BroadcastNotification.objects.all())
        for source in BROADCAST_SOURCES:
            expected = {row.title for row in rows if broadcast_source(row) == source}
            self.assertEqual(set(self.titles(source=source)), expected, source)

    def test_filters_combine(self):
        self.assertEqual(self.titles(source="team", status="live"), ["Hackathon tonight"])

    def test_unknown_values_are_refused(self):
        for params in ({"status": "soon"}, {"source": "everyone"}):
            r = hit(BroadcastNotificationListAPI, "get", PATH, "a1", ["Admins"], params)
            self.assertTrue(r.data["hasError"], params)

    def test_unpaged_mode_filters_too(self):
        r = hit(BroadcastNotificationListAPI, "get", PATH, "a1", ["Admins"], {"source": "event"})
        self.assertEqual([row["title"] for row in r.data["response"]], ["Event soon"])
