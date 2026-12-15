"""A remote poster URL is fetched by a task sent with safe_enqueue (issue 0070): once the record is
saved, with the record's id, the URL and, on a change, the old poster to delete afterwards."""

from datetime import date
from unittest import mock

from rest_framework.test import APIRequestFactory

from api.dashboard.media_content.views import OfficeHoursDetailAPI, OfficeHoursListCreateAPI
from db.events import IgMediaContentLink, MediaContent
from db.user import UserRoleLink
from mu_celery.media_content_tasks import fetch_and_attach_poster
from utils.tests.sent_tasks import Sent, sent_tasks
from utils.tests.unmanaged_db import UnmanagedDbTestCase, bearer, make_user
from utils.types import RoleType

factory = APIRequestFactory()
POSTER = "https://images.example.com/poster.png"


class PosterFetchTests(UnmanagedDbTestCase):
    MODELS = [UserRoleLink, MediaContent, IgMediaContentLink]

    def setUp(self):
        super().setUp()
        make_user("admin", {RoleType.ADMIN.value: True})
        self.auth = bearer("admin", [RoleType.ADMIN.value])

    def test_a_new_session_with_a_remote_poster_sends_the_fetch_once_it_is_saved(self):
        request = factory.post(
            "/x",
            {"title": "Talk", "date": "27/06/2026", "time": "10:00", "poster_thumbnail": POSTER},
            format="json",
            HTTP_AUTHORIZATION=self.auth,
        )
        with sent_tasks() as sent, mock.patch("api.dashboard.media_content.views._notify_new_media_content"):
            response = OfficeHoursListCreateAPI.as_view()(request)

        self.assertFalse(response.data["hasError"], response.data)
        record = MediaContent.objects.get()
        self.assertEqual(
            sent, [Sent(fetch_and_attach_poster.name, [record.id, POSTER, "posters", "poster_thumbnail"], {}, False)]
        )

    def test_a_changed_remote_poster_sends_the_fetch_with_the_old_poster_to_delete(self):
        record = MediaContent.objects.create(
            id="mc-1",
            content_type=MediaContent.ContentType.OFFICE_HOURS,
            title="Talk",
            date=date(2026, 6, 27),
            poster_thumbnail="media_content/posters/old.png",
            created_by_id="admin",
            updated_by_id="admin",
        )
        request = factory.patch("/x", {"poster_thumbnail": POSTER}, format="json", HTTP_AUTHORIZATION=self.auth)
        with sent_tasks() as sent:
            response = OfficeHoursDetailAPI.as_view()(request, record_id=record.id)

        self.assertFalse(response.data["hasError"], response.data)
        self.assertEqual(
            sent,
            [
                Sent(
                    fetch_and_attach_poster.name,
                    ["mc-1", POSTER, "posters", "poster_thumbnail", "media_content/posters/old.png"],
                    {},
                    False,
                )
            ],
        )
