"""Service clients against MySQL (issue 0090): secrets, rotation, acting for a member, dry runs (issue
0091), and the command.

Clients are made the way an operator makes them, through building_blocks.auth.service_clients and
manage.py service_client. Members are written with SQL, as in test_principals.py. Requests go
through Django's test client to an InternalAPIView under /api/v1/internal/ (urls_internal.py).
"""

import io
import logging
import time
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.conf import settings
from django.contrib.auth import hashers
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import override_settings

from building_blocks import clock
from building_blocks.auth import service_clients
from building_blocks.auth.models import ServiceClient
from building_blocks.authz.core import MEMBER
from building_blocks.messaging.models import OutboxEvent

pytestmark = [pytest.mark.mysql, pytest.mark.django_db, pytest.mark.urls("building_blocks.tests.urls_internal")]

ADMIN = settings.SYSTEM_ADMIN_ID  # the seeded user
URL = "/api/v1/internal/probe/"
MEMBER_URL = "/api/v1/internal/probe/member/"  # ActsForMember
DISCORD_ID = "123456789012345678"
LOGGERS = ("building_blocks.auth.service_clients", "building_blocks.api.service_authentication")


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    """An empty in-memory state alias, and nothing counted or remembered in this process."""
    monkeypatch.setattr(service_clients, "_local", service_clients._LocalWindows())
    monkeypatch.setattr(service_clients, "_remembered", service_clients._Remembered())
    # The counters are per minute: pinned to one, so no test's calls straddle two minutes
    # (when they did, the 11th wrong secret got 401, not 429).
    monkeypatch.setattr(service_clients, "time", SimpleNamespace(time=lambda: 600.0, monotonic=time.monotonic))
    suffix = uuid.uuid4().hex
    caches = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": f"svc-default-{suffix}"},
        "state": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": f"svc-state-{suffix}"},
    }
    with override_settings(CACHES=caches):
        yield


@pytest.fixture
def logs(caplog):
    caplog.set_level(logging.INFO, logger=LOGGERS[0])
    caplog.set_level(logging.INFO, logger=LOGGERS[1])
    return caplog


@pytest.fixture
def hashed(monkeypatch):
    """Each secret Django's hasher checks, in order."""
    checked = []

    def check(secret, stored):
        checked.append(secret)
        return hashers.check_password(secret, stored)

    monkeypatch.setattr(service_clients, "check_password", check)
    return checked


def make(name="probe-bot", *, scopes=("probe.read",), act_as=(), quota=600):
    return service_clients.create_client(
        name, scopes=scopes, act_as=act_as, quota_per_minute=quota, operator=ADMIN, reason="Probe client"
    )


def rotate(name="probe-bot", grace_hours=24):
    return service_clients.rotate_secret(name, grace_hours=grace_hours, operator=ADMIN, reason="Probe rotation")


def sign_in(issued_or_secret, name="probe-bot"):
    secret = getattr(issued_or_secret, "secret", issued_or_secret)
    return service_clients.authenticate(name, secret, ident="203.0.113.7")


def call(client, issued=None, *, secret=None, name=None, act_as=None):
    headers = {}
    if issued is not None or secret is not None:
        headers["HTTP_AUTHORIZATION"] = f"Service {name or issued.name}:{secret or issued.secret}"
    if act_as is not None:
        headers["HTTP_X_ACT_AS_DISCORD_ID"] = act_as
    return client.get(URL, **headers)


def insert(table, **values):
    columns = ", ".join(f"`{column}`" for column in values)
    marks = ", ".join(["%s"] * len(values))
    with connection.cursor() as cursor:
        cursor.execute(f"INSERT INTO `{table}` ({columns}) VALUES ({marks})", list(values.values()))


def a_member(discord_id=DISCORD_ID, **standing):
    user_id = str(uuid.uuid4())
    insert(
        "user",
        id=user_id,
        discord_id=discord_id,
        muid=f"probe-{user_id[:8]}@mulearn",
        full_name="Probe",
        email=f"probe-{user_id[:8]}@example.com",
        created_at=clock.now(),
        **standing,
    )
    return user_id


def stored(name="probe-bot") -> str:
    """The client's row as text, every column."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM service_client WHERE name = %s", [name])
        return repr(cursor.fetchone())


# ── secrets ─────────────────────────────────────────────────────────────────


def test_a_new_client_s_secret_is_stored_only_as_a_pbkdf2_hash(logs):
    issued = make(act_as=(service_clients.DISCORD_MEMBER,), quota=120)

    row = ServiceClient.objects.get(name="probe-bot")
    assert row.secret_hash.startswith("pbkdf2_sha256$")
    assert hashers.check_password(issued.secret, row.secret_hash)
    assert issued.secret not in stored()
    assert len(issued.secret) >= 43  # 32 random bytes
    assert (row.id, row.scopes, row.act_as, row.quota_per_minute, row.active) == (
        issued.client_id,
        ["probe.read"],
        ["discord_member"],
        120,
        True,
    )
    assert issued.secret not in logs.text
    assert f"service client probe-bot created by {ADMIN}: Probe client" in logs.messages


def test_each_client_gets_its_own_secret():
    assert make("probe-one").secret != make("probe-two").secret


def test_a_name_is_taken_once():
    make()

    with pytest.raises(ValueError, match="already exists"):
        make()


def test_a_client_signs_in_with_its_secret_and_only_with_it():
    issued = make()

    assert sign_in(issued).id == issued.client_id
    for name, secret in [("probe-bot", "wrong"), ("probe-bot", issued.secret[:-1]), ("other-bot", issued.secret)]:
        with pytest.raises(service_clients.InvalidCredentials):
            sign_in(secret, name=name)


def test_a_remembered_secret_is_not_hashed_again(hashed):
    issued = make()

    sign_in(issued)
    sign_in(issued)

    assert hashed == [issued.secret]


def test_a_wrong_secret_is_hashed_even_after_the_right_one_was_remembered(hashed):
    issued = make()
    sign_in(issued)

    with pytest.raises(service_clients.InvalidCredentials):
        sign_in("wrong")

    assert hashed == [issued.secret, "wrong"]


def test_a_disabled_client_is_refused_even_with_a_remembered_secret(logs):
    issued = make()
    sign_in(issued)

    service_clients.disable_client("probe-bot", operator=ADMIN, reason="Leaked")

    with pytest.raises(service_clients.InvalidCredentials):
        sign_in(issued)
    assert f"service client probe-bot disabled by {ADMIN}: Leaked" in logs.messages


# ── rotation ────────────────────────────────────────────────────────────────


def test_the_old_secret_works_during_the_grace_period_and_not_after(logs):
    old = make()
    sign_in(old)  # remembered, too
    new = rotate(grace_hours=24)

    assert sign_in(old).id == sign_in(new).id == old.client_id
    row = ServiceClient.objects.get(name="probe-bot")
    assert timedelta(hours=23, minutes=59) < row.previous_valid_until - clock.now() <= timedelta(hours=24)
    assert new.secret not in stored() and old.secret not in stored()
    assert new.secret not in logs.text

    ServiceClient.objects.filter(name="probe-bot").update(previous_valid_until=clock.now() - timedelta(seconds=1))

    with pytest.raises(service_clients.InvalidCredentials):
        sign_in(old)
    assert sign_in(new).id == old.client_id


def test_an_old_secret_first_used_during_the_grace_period_stops_working_when_it_ends():
    old = make()
    new = rotate(grace_hours=24)
    assert sign_in(old).id == old.client_id  # matched the previous hash, and remembered against it

    ServiceClient.objects.filter(name="probe-bot").update(previous_valid_until=clock.now() - timedelta(seconds=1))

    with pytest.raises(service_clients.InvalidCredentials):
        sign_in(old)
    assert sign_in(new).id == old.client_id


def test_a_rotation_without_grace_ends_the_old_secret_now():
    old = make()
    sign_in(old)

    new = rotate(grace_hours=0)

    with pytest.raises(service_clients.InvalidCredentials):
        sign_in(old)
    assert sign_in(new).id == old.client_id


def test_a_second_rotation_ends_the_first_secret():
    first = make()
    second = rotate()
    third = rotate()

    with pytest.raises(service_clients.InvalidCredentials):
        sign_in(first)
    assert sign_in(second).id == sign_in(third).id


def test_an_unknown_client_cannot_be_rotated_or_disabled():
    with pytest.raises(LookupError, match="No client is named ghost-bot"):
        rotate("ghost-bot")
    with pytest.raises(LookupError, match="No client is named ghost-bot"):
        service_clients.disable_client("ghost-bot", operator=ADMIN, reason="Gone")


# ── the internal view ───────────────────────────────────────────────────────


def test_a_client_calls_an_internal_route(client):
    issued = make()

    response = call(client, issued)

    assert response.status_code == 200
    assert response.json()["response"] == {
        "userId": None,
        "clientId": issued.client_id,
        "roles": [],
        "boundUserId": None,
    }


@pytest.mark.parametrize(
    "credentials", ["wrong secret", "unknown name", "disabled", "none", "a bearer token", "another scheme"]
)
def test_an_internal_route_is_unreachable_without_service_credentials(client, credentials):
    issued = make()
    if credentials == "disabled":
        service_clients.disable_client("probe-bot", operator=ADMIN, reason="Probe")
    response = {
        "wrong secret": lambda: call(client, issued, secret="wrong"),
        "unknown name": lambda: call(client, issued, name="ghost-bot"),
        "disabled": lambda: call(client, issued),
        "none": lambda: call(client),
        "a bearer token": lambda: client.get(URL, HTTP_AUTHORIZATION=f"Bearer {issued.secret}"),
        "another scheme": lambda: client.get(URL, HTTP_AUTHORIZATION=f"Bearer probe-bot:{issued.secret}"),
    }[credentials]()

    assert response.status_code == 401
    assert response.json()["code"] == "unauthorized"
    assert response["WWW-Authenticate"] == 'Service realm="internal"'


def test_a_client_without_the_scope_gets_403(client):
    issued = make(scopes=("other.read",))

    response = call(client, issued)

    assert response.status_code == 403
    assert response.json()["code"] == "identity_access.scope_missing"


def test_a_client_over_its_quota_gets_429(client):
    issued = make(quota=2)

    assert [call(client, issued).status_code for _ in range(3)] == [200, 200, 429]
    refused = call(client, issued)
    assert refused.json()["code"] == "rate_limited"
    assert 1 <= int(refused["Retry-After"]) <= service_clients.WINDOW_SECONDS


def test_wrong_secrets_lock_out_the_caller_but_not_a_client_already_signed_in(client):
    issued = make()
    assert call(client, issued).status_code == 200  # signed in once: remembered

    statuses = [call(client, issued, secret="wrong").status_code for _ in range(service_clients.MAX_FAILURES + 1)]

    assert statuses == [401] * service_clients.MAX_FAILURES + [429]
    assert call(client, issued).status_code == 200
    service_clients._remembered.forget_all()  # a new process
    locked_out = call(client, issued)
    assert locked_out.status_code == 429
    assert "Retry-After" in locked_out


# ── acting for a member ─────────────────────────────────────────────────────


def test_a_client_with_the_capability_acts_for_an_active_member(client, logs):
    member = a_member()
    issued = make(act_as=(service_clients.DISCORD_MEMBER,))

    response = call(client, issued, act_as=DISCORD_ID)

    assert response.status_code == 200
    assert response.json()["response"] == {
        "userId": member,
        "clientId": issued.client_id,
        "roles": [MEMBER],
        "boundUserId": member,
    }
    assert f"service client probe-bot acts as user {member}: GET {URL}" in logs.messages
    assert issued.secret not in logs.text
    assert DISCORD_ID not in logs.text


def test_a_client_without_the_capability_cannot_act_for_a_member(client):
    a_member()
    issued = make()

    response = call(client, issued, act_as=DISCORD_ID)

    assert response.status_code == 403
    assert response.json()["code"] == "identity_access.act_as_refused"


@pytest.mark.parametrize("standing", ["suspended", "suspended by", "deleted", "nobody"])
def test_a_client_cannot_act_for_someone_who_is_not_an_active_member(client, standing):
    now = clock.now()
    rows = {
        "suspended": {"suspended_at": now},
        "suspended by": {"suspended_by": ADMIN},
        "deleted": {"deleted_at": now, "deleted_by": ADMIN},
    }
    if standing != "nobody":
        a_member(**rows[standing])
    issued = make(act_as=(service_clients.DISCORD_MEMBER,))

    response = call(client, issued, act_as=DISCORD_ID)

    assert response.status_code == 404
    assert response.json()["code"] == "identity_access.member_not_linked"


def test_acting_for_one_member_never_finds_another():
    a_member(discord_id="123456789012345679")

    assert service_clients.member_for_discord_id(DISCORD_ID) is None


def test_a_view_made_for_a_member_refuses_a_call_that_names_none(client):
    issued = make(act_as=(service_clients.DISCORD_MEMBER,))
    user_id = a_member()
    headers = {"HTTP_AUTHORIZATION": f"Service {issued.name}:{issued.secret}"}

    refused = client.get(MEMBER_URL, **headers)
    allowed = client.get(MEMBER_URL, HTTP_X_ACT_AS_DISCORD_ID=DISCORD_ID, **headers)

    assert refused.status_code == 400
    assert refused.json()["code"] == "identity_access.act_as_required"
    assert allowed.status_code == 200
    assert allowed.json()["response"] == {"userId": user_id}


# ── dry runs (issue 0091) ───────────────────────────────────────────────────

WRITE_URL = "/api/v1/internal/probe/write/"


def write(client, issued, dry_run=None):
    headers = {"HTTP_AUTHORIZATION": f"Service {issued.name}:{issued.secret}"}
    if dry_run is not None:
        headers["HTTP_X_DRY_RUN"] = dry_run
    return client.post(WRITE_URL, **headers)


@pytest.mark.parametrize("value", ["true", "TRUE", " True "])
def test_a_dry_run_answers_as_the_call_would_and_writes_nothing(client, value):
    issued = make(scopes=("probe.write",))
    before = OutboxEvent.objects.count()

    response = write(client, issued, value)

    assert response.status_code == 201
    assert response["X-Dry-Run"] == "true"
    assert response.json()["response"]["eventId"]
    assert OutboxEvent.objects.count() == before


@pytest.mark.parametrize("value", [None, "false", "FALSE"])
def test_without_a_dry_run_the_call_writes(client, value):
    issued = make(scopes=("probe.write",))

    response = write(client, issued, value)

    assert response.status_code == 201
    assert "X-Dry-Run" not in response
    assert OutboxEvent.objects.filter(event_id=response.json()["response"]["eventId"]).exists()


@pytest.mark.parametrize("value", ["yes", "1", ""])
def test_any_other_value_is_refused_and_writes_nothing(client, value):
    issued = make(scopes=("probe.write",))
    before = OutboxEvent.objects.count()

    response = write(client, issued, value)

    assert response.status_code == 400
    assert response.json()["code"] == "platform.invalid_dry_run"
    assert response["X-Dry-Run"] == "true"
    assert OutboxEvent.objects.count() == before


def test_a_caller_that_hasnt_signed_in_is_refused_before_the_header_is_read(client):
    response = client.post(WRITE_URL, HTTP_X_DRY_RUN="yes")

    assert response.status_code == 401


# ── manage.py service_client ────────────────────────────────────────────────


def run(*args):
    out = io.StringIO()
    call_command("service_client", *args, stdout=out)
    return out.getvalue()


def test_create_prints_the_secret_once_and_stores_its_hash():
    output = run(
        "create", "probe-bot", "--scope", "probe.read", "--act-as", "discord_member", "--reason", "Probe", "--by", ADMIN
    )

    secret = output.splitlines()[1]
    assert output.count(secret) == 1
    row = ServiceClient.objects.get(name="probe-bot")
    assert hashers.check_password(secret, row.secret_hash)
    assert (row.scopes, row.act_as, row.quota_per_minute) == (["probe.read"], ["discord_member"], 600)


def test_rotate_prints_the_new_secret_and_the_old_one_keeps_working():
    old = make()

    output = run("rotate", "probe-bot", "--grace-hours", "2", "--reason", "Probe", "--by", ADMIN)

    new = output.splitlines()[1]
    assert sign_in(new).id == sign_in(old).id
    assert "The previous secret keeps working for 2 h." in output


def test_disable_refuses_every_secret():
    issued = make()

    output = run("disable", "probe-bot", "--reason", "Leaked", "--by", ADMIN)

    assert "probe-bot is disabled" in output
    with pytest.raises(service_clients.InvalidCredentials):
        sign_in(issued)


def test_list_shows_each_client_but_never_a_secret_or_a_hash():
    issued = make(act_as=(service_clients.DISCORD_MEMBER,))
    rotate()

    output = run("list")

    assert (
        "probe-bot: active; scopes probe.read; act as discord_member; 600 calls a minute, previous secret until"
        in output
    )
    assert issued.secret not in output
    assert "pbkdf2" not in output


def test_list_says_when_there_are_no_clients():
    assert run("list") == "No service clients.\n"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["create"], "Usage"),
        (["create", "probe-bot", "--scope", "probe.read", "--by", ADMIN], "reason"),
        (["create", "probe-bot", "--scope", "probe.read", "--reason", "Probe"], "who makes it"),
        (["create", "probe-bot", "--reason", "Probe", "--by", ADMIN], "at least one scope"),
        (
            ["create", "probe-bot", "--scope", "probe.read", "--act-as", "admin", "--reason", "r", "--by", "b"],
            "invalid choice",
        ),
        (["rotate", "ghost-bot", "--reason", "Probe", "--by", ADMIN], "No client is named ghost-bot"),
        (["disable", "ghost-bot", "--reason", "Probe", "--by", ADMIN], "No client is named ghost-bot"),
    ],
)
def test_the_command_explains_what_is_wrong(args, message):
    with pytest.raises(CommandError, match=message):
        run(*args)
