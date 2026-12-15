"""Request bodies for module views (docs/architecture/07-api-standards.md#the-compatibility-promise).

A legacy serializer refuses a key it doesn't know (the patch in mulearnbackend/__init__.py). A
module's RequestSerializer ignores one and logs it, so a newer client can send a new field to an
older server. Fields are named as in the JSON, camelCase, with ``source`` giving the snake_case
name the view reads from ``validated_data``.
"""

import logging
from collections.abc import Mapping

from rest_framework import serializers

logger = logging.getLogger(__name__)

MAX_LOGGED_KEYS = 20
MAX_LOGGED_KEY_LENGTH = 64


class RequestSerializer(serializers.Serializer):
    """A module's request body: unknown keys are dropped and logged, never refused."""

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            unknown = sorted(str(key)[:MAX_LOGGED_KEY_LENGTH] for key in data if key not in self.fields)
            if unknown:
                logger.info(
                    "%s ignored unknown keys: %s",
                    type(self).__name__,
                    ", ".join(unknown[:MAX_LOGGED_KEYS]),
                    extra={"unknown_keys": unknown[:MAX_LOGGED_KEYS]},
                )
                data = {key: value for key, value in data.items() if key in self.fields}
        return super().to_internal_value(data)
