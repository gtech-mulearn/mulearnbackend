"""RequestSerializer (issue 0091): a module's request body ignores and logs an unknown key, where a
legacy serializer refuses it (mulearnbackend/__init__.py, docs/architecture/07-api-standards.md)."""

import logging

import pytest
from rest_framework import serializers

from building_blocks.api.serializers import MAX_LOGGED_KEYS, RequestSerializer


class Body(RequestSerializer):
    discordMessageId = serializers.CharField(source="discord_message_id")
    amount = serializers.IntegerField(required=False)


class LegacyBody(serializers.Serializer):
    discordMessageId = serializers.CharField(source="discord_message_id")


def test_an_unknown_key_is_ignored_and_logged(caplog):
    body = Body(data={"discordMessageId": "123", "newField": "x"})

    with caplog.at_level(logging.INFO, logger="building_blocks.api.serializers"):
        assert body.is_valid(), body.errors

    assert body.validated_data == {"discord_message_id": "123"}
    assert "Body ignored unknown keys: newField" in caplog.text
    assert caplog.records[0].unknown_keys == ["newField"]


def test_a_legacy_serializer_still_refuses_one():
    body = LegacyBody(data={"discordMessageId": "123", "newField": "x"})

    assert not body.is_valid()
    assert body.errors == {"newField": ["Unknown field."]}


def test_known_keys_are_still_validated():
    body = Body(data={"amount": "many", "other": 1})

    assert not body.is_valid()
    assert set(body.errors) == {"discordMessageId", "amount"}


def test_the_log_line_stays_short(caplog):
    data = {"discordMessageId": "123", **{f"{'k' * 100}{number:03}": number for number in range(50)}}

    with caplog.at_level(logging.INFO, logger="building_blocks.api.serializers"):
        assert Body(data=data).is_valid()

    logged = caplog.records[0].unknown_keys
    assert len(logged) == MAX_LOGGED_KEYS
    assert all(len(key) == 64 for key in logged)


@pytest.mark.parametrize("data", [["discordMessageId"], "text", None])
def test_a_body_that_isnt_an_object_is_refused(data):
    body = Body(data=data)

    assert not body.is_valid()
