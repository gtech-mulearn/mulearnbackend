"""The admin broadcast link fits broadcast_notification.url (no database)."""
from api.notification.serializers import (
    AdminBroadcastDispatchSerializer,
    BroadcastNotificationWriteSerializer,
)


def _send(url):
    return AdminBroadcastDispatchSerializer(
        data={"title": "T", "description": "D", "redirect_url": url}
    )


def test_a_link_of_100_characters_is_accepted():
    assert _send("/" + "a" * 99).is_valid()


def test_a_longer_link_is_refused_before_anything_is_written():
    s = _send("/" + "a" * 100)
    assert not s.is_valid()
    assert "redirect_url" in s.errors


def test_send_and_edit_allow_the_same_length():
    send = AdminBroadcastDispatchSerializer().fields["redirect_url"].max_length
    edit = BroadcastNotificationWriteSerializer().fields["url"].max_length
    assert send == edit == 100
