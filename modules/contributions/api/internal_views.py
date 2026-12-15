"""The internal contributions API, for the Discord bot (issue 0091,
docs/architecture/modules/contributions.md#internal-api).

- **Who may call.** A service client holding ``contributions.write``, for the member it names in
  ``X-Act-As-Discord-Id``, which needs the client's ``discord_member`` capability. That member's
  grants decide, as they would in the app: an appraisal needs an Appraiser, a penalty a Discord
  Moderator or an admin.
- **Dry runs.** With ``X-Dry-Run: true`` a call does everything but commit, and answers as the
  real call would (building_blocks/api/dry_run.py).
- **Retries.** A command repeated after it took effect writes nothing and answers ``created``
  false; a reversal repeated answers 409 ``contributions.already_reversed``.
- **Thin.** Each view parses the body, calls one command or selector, and maps its result
  (serializers.py).
- **Documented** in the OpenAPI schema, under the Internal tag (``@extend_schema``), and in
  docs/architecture/modules/contributions.md with examples and every error code.
"""

from drf_spectacular.utils import OpenApiResponse, extend_schema

from building_blocks.api import InternalAPIView
from building_blocks.api.schema import ACT_AS_PARAMETER, DRY_RUN_PARAMETER
from building_blocks.api.service_authentication import ActsForMember, MemberNotLinked, RequireService
from building_blocks.auth.service_clients import member_for_discord_id
from modules.contributions.api import serializers as shapes
from modules.contributions.domain.errors import TaskNotAvailable, TaskNotFound
from modules.contributions.domain.keys import DISCORD, direct_key, discord_ref
from modules.contributions.selectors.submissions import task_by_hashtag, task_id_for_hashtag
from modules.contributions.services import commands

SCOPE = "contributions.write"
TAG = "Internal"

# Every route's refusals; docs/architecture/modules/contributions.md#internal-api lists each code.
REFUSALS = {
    400: OpenApiResponse(description="No member named, an invalid X-Dry-Run, or a field or value refused."),
    401: OpenApiResponse(description="Not a service client."),
    403: OpenApiResponse(description="The client lacks the scope or capability, or the member the grant."),
    404: OpenApiResponse(description="No active member has the Discord id, or nothing to act on."),
}
CONFLICT = {409: OpenApiResponse(description="The state doesn't allow it (stale generation, already reversed, ...).")}
UNAVAILABLE = {422: OpenApiResponse(description="The task takes no submission, or the entry can't be reversed.")}


def _documented(summary: str, *, request=None, ok=None, created=False, errors=None):
    """@extend_schema for a route here: its tag, both headers, and its answers."""
    responses = {200: ok, **({201: ok} if created else {}), **REFUSALS, **(errors or {})}
    return extend_schema(
        tags=[TAG],
        summary=summary,
        request=request,
        responses=responses,
        parameters=[ACT_AS_PARAMETER, DRY_RUN_PARAMETER],
    )


def _body(serializer_class, request) -> dict:
    serializer = serializer_class(data=request.data)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


def _status(created: bool) -> int:
    return 201 if created else 200


class _ForAMember(InternalAPIView):
    """Every route here: ``contributions.write``, for the member the client names."""

    required_scope = SCOPE
    permission_classes = (RequireService, ActsForMember)


class SubmissionsView(_ForAMember):
    @_documented(
        "Record a submission from a Discord message (201; 200 on a retry)",
        request=shapes.RecordSubmissionRequest,
        ok=shapes.SubmissionResponse,
        created=True,
        errors={**CONFLICT, **UNAVAILABLE},
    )
    def post(self, request):
        """Record the member's submission of the task with ``hashtag``, from a Discord message: one
        submission per task a message submits, keyed "discord:<message id>:<task id>"."""
        body = _body(shapes.RecordSubmissionRequest, request)
        task_id = task_id_for_hashtag(body["hashtag"])
        if task_id is None:
            raise TaskNotAvailable()
        result = commands.record_submission(
            principal=request.principal,
            task_id=task_id,
            source=DISCORD,
            source_ref=discord_ref(body["discord_message_id"], task_id),
            proof=body.get("proof") or None,  # a blank proof is none: a Discord message is its own
        )
        return self.ok(shapes.submission_body(result), status=_status(result.created))


class PeerApproveView(_ForAMember):
    @_documented("Peer-approve a submission", ok=shapes.SubmissionResponse, errors=CONFLICT)
    def post(self, request, submission_id):
        result = commands.peer_approve(principal=request.principal, submission_id=submission_id)
        return self.ok(shapes.submission_body(result))


class AppraiseView(_ForAMember):
    @_documented(
        "Approve or reject a submission",
        request=shapes.AppraiseRequest,
        ok=shapes.AwardResponse,
        errors=CONFLICT,
    )
    def post(self, request, submission_id):
        body = _body(shapes.AppraiseRequest, request)
        result = commands.appraise(
            principal=request.principal,
            submission_id=submission_id,
            expected_generation=body["expected_generation"],
            decision=body["decision"],
            amount=body.get("amount"),
        )
        return self.ok(shapes.award_body(result))


class ReverseView(_ForAMember):
    @_documented(
        "Reverse an award or adjustment",
        request=shapes.ReverseRequest,
        ok=shapes.ReversalResponse,
        errors={**CONFLICT, **UNAVAILABLE},
    )
    def post(self, request, entry_id):
        body = _body(shapes.ReverseRequest, request)
        result = commands.reverse_award(principal=request.principal, entry_id=entry_id, reason=body["reason"])
        return self.ok(shapes.reversal_body(result))


class PenaltiesView(_ForAMember):
    @_documented(
        "Penalise a member (201; 200 on a retry)",
        request=shapes.PenaltyRequest,
        ok=shapes.EntryResponse,
        created=True,
        errors=CONFLICT,
    )
    def post(self, request):
        """Penalise the member with ``discordUserId``, keyed "discord:<message id>:<their user id>":
        one penalty per member a message penalises."""
        body = _body(shapes.PenaltyRequest, request)
        user_id = member_for_discord_id(body["discord_user_id"])
        if user_id is None:
            raise MemberNotLinked()
        result = commands.penalize(
            principal=request.principal,
            user_id=user_id,
            amount=body["amount"],
            reason=body["reason"],
            source_ref=direct_key(DISCORD, body["discord_message_id"], user_id),
        )
        return self.ok(shapes.entry_body(result), status=_status(result.created))


class TaskByHashtagView(_ForAMember):
    @_documented("Find the live task with a hashtag (percent-encoded: %23cyber-1)", ok=shapes.TaskResponse)
    def get(self, request, hashtag):
        task = task_by_hashtag(hashtag)
        if task is None:
            raise TaskNotFound()
        return self.ok(shapes.task_body(task))
