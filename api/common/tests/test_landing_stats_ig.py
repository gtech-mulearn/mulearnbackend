"""Active interest group count in the landing stats (socket and global-count).

Real tables in in-memory SQLite. Run with the SQLite environment only:

    DATABASE_ENGINE=django.db.backends.sqlite3 DATABASE_NAME=":memory:" \\
    DATABASE_USER= DATABASE_PASSWORD= DATABASE_HOST= DATABASE_PORT= \\
    python -m pytest api/common/tests/test_landing_stats_ig.py \\
        -p no:cacheprovider --import-mode=importlib
"""
from unittest import mock

from django.core.cache import cache
from django.db.models.signals import post_delete
from rest_framework.test import APIClient

from api.common import common_consumer
from api.common.common_consumer import GlobalCount, LandingStats, landing_stats
from db.career_lab import Hiring
from db.learning_circle import LearningCircle
from db.organization import Organization
from db.task import InterestGroup, KarmaActivityLog
from db.user import Role, User, UserRoleLink
from utils.tests.unmanaged_db import UnmanagedDbTestCase, make_user
from utils.types import InterestGroupStatus


class LandingStatsActiveIgTests(UnmanagedDbTestCase):
    MODELS = [User, Role, UserRoleLink, Organization, InterestGroup, LearningCircle, KarmaActivityLog, Hiring]

    def setUp(self):
        super().setUp()
        self.layer = mock.Mock(group_send=mock.AsyncMock())
        patcher = mock.patch.object(common_consumer, "channel_layer", self.layer)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.user = make_user("creator")
        self.layer.group_send.reset_mock()

    def ig(self, name, status):
        return InterestGroup.objects.create(
            name=name, code=name[:10], status=status, created_by=self.user, updated_by=self.user
        )

    def sent(self):
        return [c.args[1]["data"]["ig_count"] for c in self.layer.group_send.await_args_list]

    def test_only_active_groups_are_counted(self):
        for status in InterestGroupStatus:
            self.ig(status.value, status.value)
        self.ig("second", "active")
        self.assertEqual(LandingStats().interest_groups_count(), 2)

    def test_every_status_change_broadcasts_the_new_count(self):
        group = self.ig("web", "requested")
        for status in ("active", "inactive", "active"):
            group.status = status
            group.save()
        # delete() would cascade into tables not created here, so remove the row
        # and send the signal delete() sends.
        rows = InterestGroup.objects.filter(pk=group.pk)
        rows._raw_delete(rows.db)
        post_delete.send(sender=InterestGroup, instance=group, using=rows.db)
        self.assertEqual(self.sent(), [0, 1, 0, 1, 0])

    def test_count_cached_by_the_old_code_is_not_served(self):
        # What a server on the previous release leaves in Redis: all groups.
        cache.set("landing_stats:ig_count", 99, 300)
        self.ig("web", "active")
        self.ig("old", "inactive")
        self.assertEqual(landing_stats.snapshot()["ig_count"], 1)
        response = APIClient().get("/api/v1/public/global-count/")
        self.assertEqual(response.json()["response"]["ig_count"], 1)
        # A server still on the old code can't overwrite the new value either.
        cache.set("landing_stats:ig_count", 99, 300)
        self.assertEqual(landing_stats.snapshot()["ig_count"], 1)

    def test_broadcasts_stay_within_one_version(self):
        self.ig("web", "active")
        group = self.layer.group_send.await_args.args[0]
        self.assertEqual(group, GlobalCount.group_name)
        self.assertNotEqual(group, "landing_stats")  # the old code's group

    def test_global_count_api_shows_the_same_number(self):
        self.ig("web", "active")
        self.ig("old", "inactive")
        response = APIClient().get("/api/v1/public/global-count/")
        self.assertEqual(response.json()["response"]["ig_count"], 1)
