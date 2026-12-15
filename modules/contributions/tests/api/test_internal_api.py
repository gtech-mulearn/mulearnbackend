"""The internal contributions API, through Django's test client (issue 0091).

Every route: who may call it, what it does, a retry that changes nothing, and a dry run that leaves
no row, no event and no wallet change. Members, roles and tasks are written with SQL; the client is
made the way an operator makes one (building_blocks.auth.service_clients).
"""

import uuid
from datetime import datetime, timezone
from urllib.parse import quote

import pytest
from django.conf import settings
from django.test import override_settings

from building_blocks.auth import service_clients
from building_blocks.messaging.models import OutboxEvent
from modules.contributions.data.models import KarmaActivityLogRow, LedgerEntryRow
from modules.contributions.policies import ADMINS, APPRAISER, DISCORD_MODERATOR
from modules.contributions.tests.services.support import audit, balance, insert

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]

ADMIN = settings.SYSTEM_ADMIN_ID  # the seeded user
BASE = "/api/v1/internal/contributions/"
KARMA = 200


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    """Empty in-memory caches, and nothing counted or remembered in this process."""
    monkeypatch.setattr(service_clients, "_local", service_clients._LocalWindows())
    monkeypatch.setattr(service_clients, "_remembered", service_clients._Remembered())
    suffix = uuid.uuid4().hex
    caches = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": f"api-default-{suffix}"},
        "state": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": f"api-state-{suffix}"},
    }
    with override_settings(CACHES=caches):
        yield


def hashtag_of(task_id: str) -> str:
    return f"#probe-{task_id[:8]}"


def discord_id() -> str:
    return f"1{uuid.uuid4().int % 10**18:018d}"  # 19 digits, as Discord's are today


def a_client(name="discord-bot", *, scopes=("contributions.write",), act_as=(service_clients.DISCORD_MEMBER,)):
    return service_clients.create_client(
        name, scopes=scopes, act_as=act_as, quota_per_minute=10_000, operator=ADMIN, reason="Probe client"
    )


@pytest.fixture
def world(wallets):
    """A bot client, a task, and members: a learner, a peer, an appraiser, an admin and a moderator,
    each with a Discord id and a wallet."""
    type_id, ig_id = str(uuid.uuid4()), str(uuid.uuid4())
    insert("task_type", id=type_id, title="Probe", **audit())
    insert("interest_group", id=ig_id, name=f"Probe {ig_id[:8]}", code=ig_id[:8], **audit())
    roles = {}

    def a_task(hashtag=None, karma=KARMA, **values):
        task_id = str(uuid.uuid4())
        insert(
            "task_list",
            id=task_id,
            hashtag=hashtag or hashtag_of(task_id),
            title="t",
            type_id=type_id,
            karma=karma,
            ig_id=ig_id,
            **values,
            **audit(),
        )
        return task_id

    def a_member(*titles):
        user_id, member_discord_id = str(uuid.uuid4()), discord_id()
        insert(
            "user",
            id=user_id,
            discord_id=member_discord_id,
            muid=f"probe-{user_id[:8]}@mulearn",
            full_name="Probe",
            email=f"probe-{user_id[:8]}@example.com",
            created_at=audit()["created_at"],
        )
        wallets(user_id)
        for title in titles:
            if title not in roles:
                roles[title] = str(uuid.uuid4())
                insert("role", id=roles[title], title=title, **audit())
            link = {"id": str(uuid.uuid4()), "user_id": user_id, "role_id": roles[title], "verified": True}
            insert("user_role_link", **link, is_active=True, created_by=ADMIN, created_at=audit()["created_at"])
        return {"user_id": user_id, "discord_id": member_discord_id}

    issued = a_client()
    task_id = a_task()
    return {
        "client": issued,
        "a_task": a_task,
        "a_member": a_member,
        "task_id": task_id,
        "hashtag": hashtag_of(task_id),
        "ig_id": ig_id,
        "learner": a_member(),
        "peer": a_member(),
        "appraiser": a_member(APPRAISER),
        "admin": a_member(ADMINS),
        "moderator": a_member(DISCORD_MODERATOR),
    }


def call(client, issued, method, path, body=None, *, member=None, dry_run=None):
    headers = {"HTTP_AUTHORIZATION": f"Service {issued.name}:{issued.secret}"}
    if member is not None:
        headers["HTTP_X_ACT_AS_DISCORD_ID"] = member["discord_id"]
    if dry_run is not None:
        headers["HTTP_X_DRY_RUN"] = dry_run
    if method == "get":
        return client.get(BASE + path, **headers)
    return client.post(BASE + path, data=body or {}, content_type="application/json", **headers)


def submit(client, world, *, member=None, message_id=None, hashtag=None, **options):
    body = {"hashtag": hashtag or world["hashtag"], "discordMessageId": message_id or discord_id()}
    return call(client, world["client"], "post", "submissions/", body, member=member or world["learner"], **options)


def submitted(client, world, **options):
    response = submit(client, world, **options)
    assert response.status_code == 201, response.json()
    return response.json()["response"]["submissionId"]


def appraise(client, world, submission_id, *, generation=1, decision="approve", member=None, **options):
    body = {"decision": decision, "expectedGeneration": generation}
    path = f"submissions/{submission_id}/appraise/"
    return call(client, world["client"], "post", path, body, member=member or world["appraiser"], **options)


def awarded(client, world):
    """A submission the appraiser approved: its id and its award entry's id."""
    submission_id = submitted(client, world)
    response = appraise(client, world, submission_id)
    assert response.status_code == 200, response.json()
    return submission_id, response.json()["response"]["entryId"]


def penalise(client, world, target, *, message_id=None, amount=50, member=None, **options):
    body = {
        "discordUserId": target["discord_id"],
        "amount": amount,
        "reason": "Spam",
        "discordMessageId": message_id or discord_id(),
    }
    return call(client, world["client"], "post", "penalties/", body, member=member or world["moderator"], **options)


def counts():
    """What a call can write: submissions, ledger entries and outbox events."""
    return (KarmaActivityLogRow.objects.count(), LedgerEntryRow.objects.count(), OutboxEvent.objects.count())


def code(response):
    return response.json()["code"]


# ── who may call ────────────────────────────────────────────────────────────

ROUTES = [
    ("post", "submissions/"),
    ("post", f"submissions/{uuid.uuid4()}/peer-approve/"),
    ("post", f"submissions/{uuid.uuid4()}/appraise/"),
    ("post", f"entries/{uuid.uuid4()}/reverse/"),
    ("post", "penalties/"),
    ("get", "tasks/by-hashtag/%23probe/"),
]


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_every_route_needs_the_scope(client, world, method, path):
    issued = a_client("other-bot", scopes=("probe.read",))

    response = call(client, issued, method, path, member=world["learner"])

    assert response.status_code == 403
    assert code(response) == "identity_access.scope_missing"


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_every_route_needs_the_discord_member_capability(client, world, method, path):
    issued = a_client("other-bot", act_as=())

    response = call(client, issued, method, path, member=world["learner"])

    assert response.status_code == 403
    assert code(response) == "identity_access.act_as_refused"


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_every_route_is_made_for_a_member(client, world, method, path):
    response = call(client, world["client"], method, path)

    assert response.status_code == 400
    assert code(response) == "identity_access.act_as_required"


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_a_token_caller_gets_401(client, method, path):
    response = getattr(client, method)(BASE + path, HTTP_AUTHORIZATION="Bearer probe-not-a-token")

    assert response.status_code == 401


# ── submissions ─────────────────────────────────────────────────────────────


def test_a_discord_submission_is_recorded_once(client, world):
    message_id = discord_id()
    before = counts()

    first = submit(client, world, message_id=message_id)
    again = submit(client, world, message_id=message_id)

    assert first.status_code == 201
    body = first.json()["response"]
    assert body == {"submissionId": body["submissionId"], "status": "submitted", "awardGeneration": 0, "created": True}
    assert again.status_code == 200
    assert again.json()["response"] == {**body, "created": False}
    row = KarmaActivityLogRow.objects.get(id=body["submissionId"])
    assert (row.user_id, row.task_id, row.source, row.source_ref, row.task_message_id) == (
        world["learner"]["user_id"],
        world["task_id"],
        "discord",
        f"discord:{message_id}:{world['task_id']}",
        message_id,
    )
    assert counts() == (before[0] + 1, before[1], before[2] + 1)  # one row, one SubmissionRecorded


def test_a_skip_level_message_records_a_submission_per_task(client, world):
    other_task = world["a_task"]()
    message_id = discord_id()

    first = submitted(client, world, message_id=message_id)
    second = submitted(client, world, message_id=message_id, hashtag=hashtag_of(other_task))

    assert first != second
    assert KarmaActivityLogRow.objects.get(id=second).source_ref == f"discord:{message_id}:{other_task}"


def test_a_dry_run_submission_records_nothing(client, world):
    message_id = discord_id()
    before = counts()

    dry = submit(client, world, message_id=message_id, dry_run="true")

    assert dry.status_code == 201
    assert dry["X-Dry-Run"] == "true"
    assert dry.json()["response"]["created"] is True
    assert counts() == before
    assert submit(client, world, message_id=message_id).json()["response"]["created"] is True


def test_a_hashtag_with_no_live_task_takes_no_submission(client, world):
    world["a_task"]("#retired-probe", active=False)

    for hashtag in ("#no-such-probe", "#retired-probe"):
        response = submit(client, world, hashtag=hashtag)

        assert response.status_code == 422
        assert code(response) == "contributions.task_not_available"


def test_a_malformed_message_id_is_a_field_error(client, world):
    response = submit(client, world, message_id="12ab")

    assert response.status_code == 400
    assert code(response) == "validation_error"
    assert list(response.json()["message"]["fields"]) == ["discordMessageId"]


def test_a_proof_link_is_kept_and_a_blank_one_is_none(client, world):
    with_link = {"hashtag": world["hashtag"], "discordMessageId": discord_id(), "proof": "https://example.com/p"}
    blank = {"hashtag": world["hashtag"], "discordMessageId": discord_id(), "proof": ""}

    linked = call(client, world["client"], "post", "submissions/", with_link, member=world["learner"])
    unlinked = call(client, world["client"], "post", "submissions/", blank, member=world["learner"])

    def proof_of(response):
        return KarmaActivityLogRow.objects.get(id=response.json()["response"]["submissionId"]).proof_link

    assert proof_of(linked) == with_link["proof"]
    assert proof_of(unlinked) is None


def test_an_unknown_key_is_ignored(client, world):
    body = {"hashtag": world["hashtag"], "discordMessageId": discord_id(), "channelName": "general"}

    response = call(client, world["client"], "post", "submissions/", body, member=world["learner"])

    assert response.status_code == 201


# ── peer approval ───────────────────────────────────────────────────────────


def peer_approve(client, world, submission_id, member=None, **options):
    path = f"submissions/{submission_id}/peer-approve/"
    return call(client, world["client"], "post", path, member=member or world["peer"], **options)


def test_a_peer_approves_once(client, world):
    submission_id = submitted(client, world)
    before = counts()

    first = peer_approve(client, world, submission_id)
    again = peer_approve(client, world, submission_id)

    assert first.status_code == again.status_code == 200
    assert first.json()["response"] == {
        "submissionId": submission_id,
        "status": "peer_approved",
        "awardGeneration": 0,
        "created": True,
    }
    assert again.json()["response"]["created"] is False
    assert counts() == (before[0], before[1], before[2] + 1)  # one SubmissionPeerApproved


def test_a_dry_run_peer_approval_changes_nothing(client, world):
    submission_id = submitted(client, world)
    before = counts()

    dry = peer_approve(client, world, submission_id, dry_run="true")

    assert dry.json()["response"]["status"] == "peer_approved"
    assert KarmaActivityLogRow.objects.get(id=submission_id).status == "submitted"
    assert counts() == before


def test_nobody_peer_approves_their_own_submission(client, world):
    submission_id = submitted(client, world)

    response = peer_approve(client, world, submission_id, member=world["learner"])

    assert response.status_code == 403
    assert code(response) == "contributions.self_approval_not_allowed"


# ── appraisal ───────────────────────────────────────────────────────────────


def test_an_appraiser_awards_a_submission_once(client, world):
    learner = world["learner"]["user_id"]
    submission_id = submitted(client, world)
    before = counts()

    first = appraise(client, world, submission_id)
    again = appraise(client, world, submission_id)

    assert first.status_code == again.status_code == 200
    body = first.json()["response"]
    assert body == {
        "submissionId": submission_id,
        "status": "approved",
        "awardGeneration": 1,
        "entryId": body["entryId"],
        "amount": KARMA,
        "created": True,
    }
    assert again.json()["response"]["created"] is False
    assert balance(learner) == KARMA
    assert counts() == (before[0], before[1] + 1, before[2] + 2)  # SubmissionApproved, KarmaAwarded


def test_the_appraiser_gives_a_variable_karma_tasks_amount(client, world):
    task_id = world["a_task"](karma=0, variable_karma=True)
    submission_id = submitted(client, world, hashtag=hashtag_of(task_id))
    path = f"submissions/{submission_id}/appraise/"
    without = {"decision": "approve", "expectedGeneration": 1}

    refused = call(client, world["client"], "post", path, without, member=world["appraiser"])
    approved = call(client, world["client"], "post", path, {**without, "amount": 120}, member=world["appraiser"])

    assert refused.status_code == 400
    assert code(refused) == "contributions.invalid_amount"
    assert approved.json()["response"]["amount"] == 120
    assert balance(world["learner"]["user_id"]) == 120


def test_a_rejection_awards_nothing(client, world):
    submission_id = submitted(client, world)

    response = appraise(client, world, submission_id, decision="reject")

    assert response.status_code == 200
    assert response.json()["response"] == {
        "submissionId": submission_id,
        "status": "rejected",
        "awardGeneration": 0,  # a rejection awards no generation
        "entryId": None,
        "amount": 0,
        "created": True,
    }
    assert balance(world["learner"]["user_id"]) == 0


def test_a_dry_run_appraisal_moves_no_karma(client, world):
    learner = world["learner"]["user_id"]
    submission_id = submitted(client, world)
    before = counts()

    dry = appraise(client, world, submission_id, dry_run="true")

    assert dry.status_code == 200
    assert dry.json()["response"]["amount"] == KARMA
    assert balance(learner) == 0
    assert KarmaActivityLogRow.objects.get(id=submission_id).status == "submitted"
    assert counts() == before


def test_a_member_who_isnt_an_appraiser_cannot_appraise(client, world):
    submission_id = submitted(client, world)

    response = appraise(client, world, submission_id, member=world["peer"])

    assert response.status_code == 403
    assert code(response) == "identity_access.forbidden"


def test_an_appraisal_of_a_generation_that_moved_on_is_refused(client, world):
    submission_id = submitted(client, world)

    response = appraise(client, world, submission_id, generation=2)

    assert response.status_code == 409
    assert code(response) == "contributions.stale_generation"


def test_an_unknown_decision_is_the_commands_own_error(client, world):
    submission_id = submitted(client, world)

    response = appraise(client, world, submission_id, decision="maybe")

    assert response.status_code == 400
    assert code(response) == "contributions.invalid_decision"


# ── reversal ────────────────────────────────────────────────────────────────


def reverse(client, world, entry_id, member=None, **options):
    body = {"reason": "Awarded twice"}
    return call(
        client,
        world["client"],
        "post",
        f"entries/{entry_id}/reverse/",
        body,
        member=member or world["admin"],
        **options,
    )


def test_an_admin_reverses_an_award_once(client, world):
    learner = world["learner"]["user_id"]
    _, entry_id = awarded(client, world)
    before = counts()

    first = reverse(client, world, entry_id)
    again = reverse(client, world, entry_id)

    assert first.status_code == 200
    body = first.json()["response"]
    assert body == {"entryId": body["entryId"], "reversedEntryId": entry_id, "amount": -KARMA}
    assert again.status_code == 409
    assert code(again) == "contributions.already_reversed"
    assert balance(learner) == 0
    assert counts() == (before[0], before[1] + 1, before[2] + 1)  # one KarmaReversed


def test_a_dry_run_reversal_takes_nothing_back(client, world):
    learner = world["learner"]["user_id"]
    submission_id, entry_id = awarded(client, world)
    before = counts()

    dry = reverse(client, world, entry_id, dry_run="true")

    assert dry.json()["response"]["amount"] == -KARMA
    assert balance(learner) == KARMA
    assert KarmaActivityLogRow.objects.get(id=submission_id).status == "approved"
    assert counts() == before


def test_a_member_who_isnt_an_admin_cannot_reverse(client, world):
    _, entry_id = awarded(client, world)

    response = reverse(client, world, entry_id, member=world["appraiser"])

    assert response.status_code == 403
    assert code(response) == "identity_access.forbidden"


# ── penalties ───────────────────────────────────────────────────────────────


def test_a_moderator_penalises_a_member_once(client, world):
    target = world["learner"]
    message_id = discord_id()
    before = counts()

    first = penalise(client, world, target, message_id=message_id)
    again = penalise(client, world, target, message_id=message_id)

    assert first.status_code == 201
    body = first.json()["response"]
    assert body == {"entryId": body["entryId"], "amount": -50, "created": True}
    assert again.status_code == 200
    assert again.json()["response"] == {**body, "created": False}
    entry = LedgerEntryRow.objects.get(entry_uuid=body["entryId"])
    assert (entry.user_id, entry.source, entry.source_ref) == (
        target["user_id"],
        "penalty",
        f"discord:{message_id}:{target['user_id']}",
    )
    assert balance(target["user_id"]) == -50
    assert counts() == (before[0], before[1] + 1, before[2] + 1)  # one KarmaPenalized


def test_one_message_penalises_each_member_it_names(client, world):
    message_id = discord_id()

    for target in (world["learner"], world["peer"]):
        assert penalise(client, world, target, message_id=message_id).status_code == 201

    assert balance(world["learner"]["user_id"]) == balance(world["peer"]["user_id"]) == -50


def test_a_dry_run_penalty_takes_nothing(client, world):
    target = world["learner"]
    before = counts()

    dry = penalise(client, world, target, dry_run="true")

    assert dry.status_code == 201
    assert dry.json()["response"]["amount"] == -50
    assert balance(target["user_id"]) == 0
    assert counts() == before


def test_a_penalty_for_someone_who_isnt_a_member_is_refused(client, world):
    response = penalise(client, world, {"discord_id": discord_id()})

    assert response.status_code == 404
    assert code(response) == "identity_access.member_not_linked"


def test_a_member_who_isnt_a_moderator_cannot_penalise(client, world):
    response = penalise(client, world, world["peer"], member=world["learner"])

    assert response.status_code == 403
    assert code(response) == "identity_access.forbidden"


# ── tasks ───────────────────────────────────────────────────────────────────


def by_hashtag(client, world, hashtag):
    return call(client, world["client"], "get", f"tasks/by-hashtag/{quote(hashtag, safe='')}/", member=world["learner"])


def test_a_task_is_found_by_its_hashtag_in_any_case(client, world):
    response = by_hashtag(client, world, world["hashtag"].upper())

    assert response.status_code == 200
    assert response.json()["response"] == {
        "taskId": world["task_id"],
        "hashtag": world["hashtag"],
        "karma": KARMA,
        "bonusKarma": 0,  # task_list.bonus_karma defaults to 0
        "bonusTime": None,
        "variableKarma": False,
        "igId": world["ig_id"],
        "orgId": None,
    }


def test_a_tasks_bonus_closes_at_an_rfc_3339_time(client, world):
    closes = datetime(2027, 1, 1, tzinfo=timezone.utc)
    task_id = world["a_task"](bonus_karma=50, bonus_time=closes)

    response = by_hashtag(client, world, hashtag_of(task_id))

    task = response.json()["response"]
    assert (task["bonusKarma"], task["bonusTime"]) == (50, "2027-01-01T00:00:00.000Z")


def test_a_variable_karma_task_says_so(client, world):
    # The bot asks the appraiser for an amount only when the task says its karma varies.
    task_id = world["a_task"](karma=0, variable_karma=True)

    task = by_hashtag(client, world, hashtag_of(task_id)).json()["response"]

    assert (task["karma"], task["variableKarma"]) == (0, True)


def test_a_hashtag_with_no_live_task_is_not_found(client, world):
    response = by_hashtag(client, world, "#no-such-probe")

    assert response.status_code == 404
    assert code(response) == "contributions.task_not_found"
