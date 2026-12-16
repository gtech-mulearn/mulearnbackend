"""Request and response shapes for this module's API.

Requests are RequestSerializers: an unknown key is ignored and logged, never refused. Responses are
built by the ``*_body`` functions; the ``*Response`` serializers document the same keys in the
OpenAPI schema (tests/api/test_heartbeat.py checks both agree).
"""

from rest_framework import serializers

from building_blocks.api.serializers import RequestSerializer
from building_blocks.messaging.events import rfc3339
from modules.integrations.contracts import Heartbeat

# A count over one window; far above what one bot sees in an hour.
MAX_COUNT = 1_000_000
MAX_WINDOW_SECONDS = 3600


class HeartbeatRequest(RequestSerializer):
    processed = serializers.IntegerField(min_value=0, max_value=MAX_COUNT)
    channelActivity = serializers.IntegerField(source="channel_activity", min_value=0, max_value=MAX_COUNT)
    windowSeconds = serializers.IntegerField(source="window_seconds", min_value=1, max_value=MAX_WINDOW_SECONDS)


class HeartbeatResponse(serializers.Serializer):
    client = serializers.CharField()
    processed = serializers.IntegerField()
    channelActivity = serializers.IntegerField()
    windowSeconds = serializers.IntegerField()
    receivedAt = serializers.DateTimeField()


def heartbeat_body(beat: Heartbeat) -> dict:
    return {
        "client": beat.client,
        "processed": beat.processed,
        "channelActivity": beat.channel_activity,
        "windowSeconds": beat.window_seconds,
        "receivedAt": rfc3339(beat.received_at),
    }
