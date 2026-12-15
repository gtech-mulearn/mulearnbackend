"""The register views' tasks (issue 0070). The Discord onboarding task carries the user's Discord
access token, so it is sent with send_on_commit and never stored: a refused send fails the request,
as .delay() did. The welcome email is sent with safe_enqueue."""

from unittest import mock

from kombu.exceptions import OperationalError as BrokerError
from rest_framework.test import APIRequestFactory

from api.register import register_views, serializers
from db.user import UserRoleLink
from mu_celery.task import onboard_user, send_email
from utils.tests.sent_tasks import Sent, sent_tasks
from utils.tests.unmanaged_db import UnmanagedDbTestCase, bearer, make_user

factory = APIRequestFactory()


def discord_grants(token):
    return mock.patch.object(
        register_views.requests, "post", return_value=mock.Mock(status_code=200, json=lambda: {"access_token": token})
    )


class ConnectDiscordTests(UnmanagedDbTestCase):
    MODELS = [UserRoleLink]

    def setUp(self):
        super().setUp()
        make_user("u1")
        self.request = factory.get("/x", {"code": "discord-code"}, HTTP_AUTHORIZATION=bearer("u1", []))

    def test_the_onboarding_task_is_sent_with_the_access_token(self):
        with sent_tasks() as sent, discord_grants("discord-token"):
            response = register_views.ConnectDiscordAPI.as_view()(self.request)

        self.assertFalse(response.data["hasError"], response.data)
        self.assertEqual(sent, [Sent(onboard_user.name, ["discord-token", "u1"], {}, False)])

    def test_a_refused_send_fails_the_request_and_never_stores_the_token(self):
        with sent_tasks(refuse=BrokerError("the broker is down")), discord_grants("discord-token"), mock.patch(
            "building_blocks.messaging.enqueue.store"
        ) as store, self.assertRaises(BrokerError):
            register_views.ConnectDiscordAPI.as_view()(self.request)

        store.assert_not_called()


class RegisterEmailTests(UnmanagedDbTestCase):
    MODELS = [UserRoleLink]

    def test_the_welcome_email_is_sent_with_the_new_users_details(self):
        user = make_user("u1")
        request = factory.post(
            "/x", {"user": {"full_name": "u1", "email": "u1@test.invalid", "password": "pw"}}, format="json"
        )
        with sent_tasks() as sent, mock.patch.object(
            serializers.RegisterSerializer, "is_valid", return_value=True
        ), mock.patch.object(serializers.RegisterSerializer, "save", return_value=user), mock.patch.object(
            register_views, "get_auth_token", return_value={"accessToken": "a", "refreshToken": "r"}
        ):
            response = register_views.RegisterDataAPI.as_view()(request)

        self.assertFalse(response.data["hasError"], response.data)
        details = {"id": "u1", "muid": "u1@mulearn", "email": "u1@test.invalid", "role": None, "full_name": "u1"}
        self.assertEqual(
            sent,
            [Sent(send_email.name, [details, "YOUR TICKET TO \u00b5FAM IS HERE!", ["user_registration.html"]], {}, False)],
        )
