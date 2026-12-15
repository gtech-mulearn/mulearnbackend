"""Request and response shapes for this module's API.

Requests are RequestSerializers: an unknown key is ignored and logged, never refused. A field the
command validates itself, such as a decision, a reason, an amount or a proof, is passed through as
sent, so its error is the command's own code (``contributions.invalid_decision`` and so on).
Responses are built from the commands' results, camelCase, by the ``*_body`` functions. The
``*Response`` serializers document the same keys in the OpenAPI schema; tests check both agree
(tests/api/test_internal_api_schema.py).
"""

from rest_framework import serializers

from building_blocks.api.serializers import RequestSerializer
from building_blocks.messaging.events import rfc3339
from modules.contributions.contracts import AwardResult, EntryResult, ReversalResult, SubmissionResult, TaskDTO
from modules.contributions.domain.keys import is_snowflake

MAX_HASHTAG_LENGTH = 75  # task_list.hashtag


def _discord_id(value: str) -> None:
    if not is_snowflake(value):
        raise serializers.ValidationError("A Discord id is a string of digits, at most 20, with no leading zero.")


class DiscordIdField(serializers.CharField):
    """A Discord id, best sent as a string: a JSON number above 2**53 loses digits in JavaScript."""

    def __init__(self, **kwargs):
        super().__init__(max_length=20, validators=[_discord_id], **kwargs)


class RecordSubmissionRequest(RequestSerializer):
    hashtag = serializers.CharField(max_length=MAX_HASHTAG_LENGTH)
    discordMessageId = DiscordIdField(source="discord_message_id")
    proof = serializers.CharField(required=False, allow_null=True, allow_blank=True, trim_whitespace=False)


class AppraiseRequest(RequestSerializer):
    decision = serializers.CharField(allow_blank=True)
    expectedGeneration = serializers.IntegerField(source="expected_generation")
    amount = serializers.IntegerField(required=False, allow_null=True)


class ReverseRequest(RequestSerializer):
    reason = serializers.CharField(allow_blank=True, trim_whitespace=False)


class PenaltyRequest(RequestSerializer):
    discordUserId = DiscordIdField(source="discord_user_id")
    amount = serializers.IntegerField()
    reason = serializers.CharField(allow_blank=True, trim_whitespace=False)
    discordMessageId = DiscordIdField(source="discord_message_id")


class SubmissionResponse(serializers.Serializer):
    submissionId = serializers.CharField()
    status = serializers.CharField()
    awardGeneration = serializers.IntegerField()
    created = serializers.BooleanField(help_text="False when the call repeated one that took effect.")


class AwardResponse(serializers.Serializer):
    submissionId = serializers.CharField()
    status = serializers.CharField()
    awardGeneration = serializers.IntegerField()
    entryId = serializers.CharField(allow_null=True, help_text="Null for a rejection.")
    amount = serializers.IntegerField()
    created = serializers.BooleanField()


class ReversalResponse(serializers.Serializer):
    entryId = serializers.CharField()
    reversedEntryId = serializers.CharField()
    amount = serializers.IntegerField()


class EntryResponse(serializers.Serializer):
    entryId = serializers.CharField()
    amount = serializers.IntegerField(help_text="Negative: the karma taken.")
    created = serializers.BooleanField()


class TaskResponse(serializers.Serializer):
    taskId = serializers.CharField()
    hashtag = serializers.CharField()
    karma = serializers.IntegerField(allow_null=True)
    bonusKarma = serializers.IntegerField(allow_null=True)
    bonusTime = serializers.DateTimeField(allow_null=True, help_text="RFC 3339, UTC.")
    variableKarma = serializers.BooleanField()
    igId = serializers.CharField(allow_null=True)
    orgId = serializers.CharField(allow_null=True)


def submission_body(result: SubmissionResult) -> dict:
    return {
        "submissionId": result.submission_id,
        "status": result.status,
        "awardGeneration": result.award_generation,
        "created": result.created,
    }


def award_body(result: AwardResult) -> dict:
    return {
        "submissionId": result.submission_id,
        "status": result.status,
        "awardGeneration": result.award_generation,
        "entryId": result.entry_id,
        "amount": result.amount,
        "created": result.created,
    }


def reversal_body(result: ReversalResult) -> dict:
    return {"entryId": result.entry_id, "reversedEntryId": result.reversed_entry_id, "amount": result.amount}


def entry_body(result: EntryResult) -> dict:
    return {"entryId": result.entry_id, "amount": result.amount, "created": result.created}


def task_body(task: TaskDTO) -> dict:
    return {
        "taskId": task.task_id,
        "hashtag": task.hashtag,
        "karma": task.karma,
        "bonusKarma": task.bonus_karma,
        "bonusTime": None if task.bonus_time is None else rfc3339(task.bonus_time),
        "variableKarma": task.variable_karma,
        "igId": task.ig_id,
        "orgId": task.org_id,
    }
