"""Hiring counts in the landing-stats websocket payload.

Real tables in in-memory SQLite. Run with the SQLite environment only:

    DATABASE_ENGINE=django.db.backends.sqlite3 DATABASE_NAME=":memory:" \\
    DATABASE_USER= DATABASE_PASSWORD= DATABASE_HOST= DATABASE_PORT= \\
    python -m pytest api/common/tests/test_landing_stats_hiring.py \\
        -p no:cacheprovider --import-mode=importlib
"""
from datetime import timedelta
from unittest import mock

from asgiref.sync import async_to_sync
from channels.layers import InMemoryChannelLayer
from channels.testing import WebsocketCommunicator
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from api.common import common_consumer
from api.common.common_consumer import GlobalCount, LandingStats, landing_stats
from db.career_lab import Hiring
from db.learning_circle import LearningCircle
from db.organization import Organization
from db.task import InterestGroup, KarmaActivityLog
from db.user import Role, User, UserRoleLink
from utils.tests.unmanaged_db import UnmanagedDbTestCase


def hiring(days, **kwargs):
    return Hiring.objects.create(
        role="Dev", organization="Org", lastdate=timezone.now().date() + timedelta(days=days), **kwargs
    )


class LandingStatsHiringTests(UnmanagedDbTestCase):
    MODELS = [User, Role, UserRoleLink, Organization, InterestGroup, LearningCircle, KarmaActivityLog, Hiring]

    def setUp(self):
        super().setUp()
        self.layer = mock.Mock(group_send=mock.AsyncMock())
        patcher = mock.patch.object(common_consumer, "channel_layer", self.layer)
        patcher.start()
        self.addCleanup(patcher.stop)

    def sent(self):
        """hiring_count of every broadcast so far."""
        return [c.args[1]["data"]["hiring_count"] for c in self.layer.group_send.await_args_list]

    def test_no_postings_gives_zeros(self):
        self.assertEqual(landing_stats.snapshot()["hiring_count"], {"ongoing": 0, "total": 0})

    def test_last_date_today_is_still_ongoing(self):
        for days in (-1, 0, 1):
            hiring(days)
        self.assertEqual(LandingStats().hiring_count(), {"ongoing": 2, "total": 3})

    def test_ongoing_matches_the_public_career_lab_list(self):
        for days in (-30, -1, 0, 5):
            hiring(days)
        listed = APIClient().get("/api/v1/public/career-lab/ongoing/").json()["response"]["pagination"]["count"]
        self.assertEqual(LandingStats().hiring_count()["ongoing"], listed)

    def test_create_edit_and_delete_each_broadcast_fresh_counts(self):
        job = hiring(3)
        job.lastdate = timezone.now().date() - timedelta(days=1)
        job.save()
        job.delete()
        self.assertEqual(
            self.sent(), [{"ongoing": 1, "total": 1}, {"ongoing": 0, "total": 1}, {"ongoing": 0, "total": 0}]
        )

    def test_rolled_back_posting_is_not_broadcast(self):
        with self.assertRaises(RuntimeError), transaction.atomic():
            hiring(3)
            raise RuntimeError
        self.assertEqual(self.sent(), [])

    def test_broadcast_failure_does_not_fail_the_write(self):
        self.layer.group_send.side_effect = ConnectionError("redis down")
        hiring(3)
        self.assertEqual(Hiring.objects.count(), 1)

    def test_expired_posting_drops_out_when_the_cache_expires(self):
        hiring(0)
        self.assertEqual(landing_stats.snapshot()["hiring_count"]["ongoing"], 1)
        tomorrow = timezone.now() + timedelta(days=1)
        with mock.patch.object(common_consumer.timezone, "now", return_value=tomorrow):
            cache.delete(LandingStats.CACHE_PREFIX + "hiring_count")  # what the TTL does
            self.assertEqual(landing_stats.snapshot()["hiring_count"], {"ongoing": 0, "total": 1})

    def test_socket_sends_the_counts_on_connect(self):
        hiring(-1)
        hiring(1)
        landing_stats.snapshot()

        async def connect():
            with mock.patch("channels.consumer.get_channel_layer", return_value=InMemoryChannelLayer()):
                socket = WebsocketCommunicator(GlobalCount.as_asgi(), "/ws/v1/public/landing-stats/")
                connected, _ = await socket.connect()
                data = await socket.receive_json_from()
                await socket.disconnect()
                return connected, data

        connected, data = async_to_sync(connect)()
        self.assertTrue(connected)
        self.assertEqual(data["hiring_count"], {"ongoing": 1, "total": 2})
        self.assertEqual(set(data), set(LandingStats.PARTS))
