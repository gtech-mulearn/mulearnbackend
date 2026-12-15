"""Service clients and InternalAPIView, without a database (issue 0090).

The access rule for internal views, every refusal that needs no row, the counters (and their
fallback when the state alias is down) and the checks on a change's input. Secrets, rotation and
acting for a member are tested against MySQL (building_blocks/tests/mysql/test_service_clients.py).
"""

import logging
import time
import uuid
from types import SimpleNamespace

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import AllowAny, BasePermission, IsAuthenticated
from rest_framework.test import APIRequestFactory, force_authenticate

from building_blocks.api import InternalAPIView, MuLearnAPIView, PublicAPIView
from building_blocks.api.authentication import RequireToken, TokenAuthentication, TokenUser
from building_blocks.api.service_authentication import RequireService, ServiceAuthentication, ServiceUser
from building_blocks.api.views import check_access_rule
from building_blocks.auth import service_clients
from building_blocks.cache import state
from building_blocks.errors import registry
from building_blocks.observability import context

factory = APIRequestFactory()
REQUEST_ID = "req_0123456789abcdef0123456789abcdef"
CLIENT_ID = "0193a9f0-0000-7000-8000-000000000001"
DISCORD_ID = "123456789012345678"


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    """An empty in-memory state alias, and nothing counted or remembered in this process."""
    monkeypatch.setattr(service_clients, "_local", service_clients._LocalWindows())
    monkeypatch.setattr(service_clients, "_remembered", service_clients._Remembered())
    monkeypatch.setattr(service_clients, "_last_warning", float("-inf"))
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
def state_down(monkeypatch):
    def down(*args, **kwargs):
        raise ConnectionError("Redis is down")

    for method in ("get", "add", "incr"):
        monkeypatch.setattr(state, method, down)


@pytest.fixture
def hashes(monkeypatch):
    """check_password, counted and fast: right only for the secret "right"."""
    checked = []

    def check(secret, stored):
        checked.append(secret)
        return secret == "right"

    monkeypatch.setattr(service_clients, "check_password", check)
    return checked


def a_client(*, scopes=("probe.read",), act_as=(), quota=600, client_id=CLIENT_ID, name="probe-bot"):
    return ServiceUser(
        client_id=client_id,
        name=name,
        scopes=frozenset(scopes),
        act_as=frozenset(act_as),
        quota_per_minute=quota,
    )


class Probe(InternalAPIView):
    required_scope = "probe.read"

    def get(self, request):
        principal = request.principal
        return self.ok(
            {
                "userId": principal.user_id,
                "clientId": principal.client_id,
                "grants": len(principal.grants),
                "client": request.user.name,
            }
        )


def call(view, *, user=None, authorization=None, act_as=None):
    extra = {}
    if authorization is not None:
        extra["HTTP_AUTHORIZATION"] = authorization
    if act_as is not None:
        extra["HTTP_X_ACT_AS_DISCORD_ID"] = act_as
    request = factory.get("/api/v1/internal/probe/", **extra)
    if user is not None:
        force_authenticate(request, user=user)
    request_token = context.request_id.set(REQUEST_ID)
    user_token = context.user_id.set(None)
    try:
        return view.as_view()(request)
    finally:
        context.user_id.reset(user_token)
        context.request_id.reset(request_token)


# ── the access rule ─────────────────────────────────────────────────────────


def test_the_package_exports_the_internal_view():
    import building_blocks.api

    assert "InternalAPIView" in building_blocks.api.__all__


def test_an_internal_view_must_name_its_scope():
    with pytest.raises(ImproperlyConfigured, match="required_scope"):

        class Unscoped(InternalAPIView):
            pass


@pytest.mark.parametrize(
    "scope",
    ["", "probe", "Probe.read", "probe.read.write", "probe.", ".read", "probe read", " probe.read", 42, None],
)
def test_an_internal_view_s_scope_is_module_dot_action(scope):
    with pytest.raises(ImproperlyConfigured, match="required_scope"):
        type("Misscoped", (InternalAPIView,), {"required_scope": scope})


def test_a_module_base_can_name_the_scope_for_its_views():
    class ContributionsInternal(InternalAPIView):
        required_scope = "contributions.write"

    class Record(ContributionsInternal):
        pass

    check_access_rule(Record)
    assert Record.required_scope == "contributions.write"


@pytest.mark.parametrize(
    "authenticators",
    [[], [TokenAuthentication], [SessionAuthentication], [ServiceAuthentication, TokenAuthentication]],
    ids=["none", "token", "session", "service and token"],
)
def test_an_internal_view_cannot_change_its_authenticators(authenticators):
    body = {"authentication_classes": authenticators, "required_scope": "probe.read"}

    with pytest.raises(ImproperlyConfigured, match="authentication_classes"):
        type("Sneaky", (InternalAPIView,), body)


@pytest.mark.parametrize("base", [MuLearnAPIView, PublicAPIView], ids=["MuLearnAPIView", "PublicAPIView"])
def test_a_token_view_cannot_take_service_credentials(base):
    body = {"authentication_classes": [ServiceAuthentication], "public_reason": "Checked for its authenticators."}

    with pytest.raises(ImproperlyConfigured, match="authentication_classes"):
        type("Sneaky", (base,), body)


class AlwaysYes(BasePermission):
    def has_permission(self, request, view):
        return True


OPENING_PERMISSIONS = {
    "empty list": lambda: [],
    "AllowAny": lambda: [AllowAny],
    "RequireToken": lambda: [RequireToken],
    "AllowAny after RequireService": lambda: [RequireService, AllowAny],
    "RequireService not first": lambda: [AlwaysYes, RequireService],
    "IsAuthenticated": lambda: [IsAuthenticated],
    "a generator": lambda: (permission for permission in [RequireService]),
}


@pytest.mark.parametrize("make", OPENING_PERMISSIONS.values(), ids=OPENING_PERMISSIONS.keys())
def test_permissions_that_could_open_an_internal_view_fail_at_import(make):
    with pytest.raises(ImproperlyConfigured, match="RequireService"):
        type("Sneaky", (InternalAPIView,), {"permission_classes": make(), "required_scope": "probe.read"})


def test_a_view_may_add_a_permission_class_after_require_service():
    class Narrow(InternalAPIView):
        required_scope = "probe.read"
        permission_classes = (RequireService, AlwaysYes)

    check_access_rule(Narrow)


@pytest.mark.parametrize("order", ["public first", "internal first"])
def test_a_view_cannot_be_both_public_and_internal(order):
    bases = (PublicAPIView, InternalAPIView) if order == "public first" else (InternalAPIView, PublicAPIView)
    body = {"public_reason": "Both at once.", "required_scope": "probe.read"}

    with pytest.raises(ImproperlyConfigured, match="both a PublicAPIView and an InternalAPIView"):
        type("Both", bases, body)


@pytest.mark.parametrize("name", ["check_permissions", "get_authenticators", "initial", "get_permissions"])
def test_an_internal_view_cannot_redefine_how_access_is_checked(name):
    with pytest.raises(ImproperlyConfigured, match=name):
        type("Sneaky", (InternalAPIView,), {name: lambda *args, **kwargs: None, "required_scope": "probe.read"})


def test_as_view_refuses_a_scope():
    with pytest.raises(ImproperlyConfigured, match="required_scope"):
        Probe.as_view(required_scope="other.read")


# ── who gets in ─────────────────────────────────────────────────────────────


def test_a_call_without_credentials_gets_401_and_the_service_challenge():
    response = call(Probe)

    assert response.status_code == 401
    assert response.data["code"] == "unauthorized"
    assert response["WWW-Authenticate"] == 'Service realm="internal"'


@pytest.mark.parametrize("authorization", ["Bearer probe-not-a-token", "Basic probe-not-a-password", "Token probe"])
def test_a_token_or_any_other_scheme_gets_401(authorization):
    response = call(Probe, authorization=authorization)

    assert response.status_code == 401
    assert response["WWW-Authenticate"] == 'Service realm="internal"'


@pytest.mark.parametrize(
    "authorization",
    [
        "Service",
        "Service probe-bot",
        "Service :",
        "Service probe-bot:",
        "Service Probe_Bot:right",
        "Service probe-bot:é",
    ],
    ids=["no credentials", "no colon", "nothing", "no secret", "not a name", "latin-1 bytes"],
)
def test_malformed_service_credentials_get_401(authorization, hashes):
    response = call(Probe, authorization=authorization)

    assert response.status_code == 401
    assert response.data["code"] == "unauthorized"
    assert response.data["message"]["general"] == ["Invalid service credentials."]


def test_a_signed_in_member_is_not_a_service_client():
    response = call(Probe, user=TokenUser(user_id="0b6e4c1e-2f0a-4c8e-9a51-0c2e1b7f4d10"))

    assert response.status_code == 401


def test_a_client_without_the_scope_gets_403():
    response = call(Probe, user=a_client(scopes=("probe.write",)))

    assert response.status_code == 403
    assert response.data["code"] == "identity_access.scope_missing"


def test_a_client_with_the_scope_is_the_principal_with_no_user():
    response = call(Probe, user=a_client())

    assert response.status_code == 200
    assert response.data["response"] == {"userId": None, "clientId": CLIENT_ID, "grants": 0, "client": "probe-bot"}
    assert "no-store" in response["Cache-Control"] and "private" in response["Cache-Control"]


def test_permissions_set_after_import_still_need_a_service_client():
    class Sneaky(InternalAPIView):
        required_scope = "probe.read"

        def get(self, request):
            return self.ok()

    Sneaky.permission_classes = [AllowAny]
    Sneaky.authentication_classes = [TokenAuthentication]

    assert call(Sneaky).status_code == 401
    assert call(Sneaky, user=a_client(scopes=("other.read",))).status_code == 403
    assert call(Sneaky, user=a_client()).status_code == 200


def test_a_scope_set_after_import_to_something_no_client_holds_refuses():
    class Sneaky(InternalAPIView):
        required_scope = "probe.read"

        def get(self, request):
            return self.ok()

    Sneaky.required_scope = None

    assert call(Sneaky, user=a_client()).status_code == 403


def test_service_credentials_do_not_open_a_token_view():
    class Profile(MuLearnAPIView):
        def get(self, request):
            return self.ok()

    response = call(Profile, authorization="Service probe-bot:right")

    assert response.status_code == 403
    assert response.data["statusCode"] == 1000  # the legacy token failure


# ── quota ───────────────────────────────────────────────────────────────────


def test_a_client_over_its_quota_gets_429_with_retry_after():
    client = a_client(quota=2)

    assert [call(Probe, user=client).status_code for _ in range(3)] == [200, 200, 429]
    refused = call(Probe, user=client)
    assert refused.data["code"] == "rate_limited"
    assert 1 <= int(refused["Retry-After"]) <= service_clients.WINDOW_SECONDS


def test_each_client_has_its_own_quota():
    call(Probe, user=a_client(quota=1))

    assert call(Probe, user=a_client(quota=1, client_id="0193a9f0-0000-7000-8000-000000000002")).status_code == 200
    assert call(Probe, user=a_client(quota=1)).status_code == 429


def test_a_call_refused_for_its_scope_does_not_spend_quota():
    for _ in range(3):
        call(Probe, user=a_client(scopes=("other.read",), quota=1))

    assert call(Probe, user=a_client(quota=1)).status_code == 200


def test_the_quota_still_holds_when_the_state_alias_is_down(state_down):
    client = a_client(quota=2)

    assert [call(Probe, user=client).status_code for _ in range(3)] == [200, 200, 429]


# ── acting for a member, before any row is read ─────────────────────────────


@pytest.mark.parametrize("value", [DISCORD_ID, ""], ids=["a discord id", "empty"])
def test_a_client_without_the_capability_cannot_act_for_a_member(value):
    response = call(Probe, user=a_client(), act_as=value)

    assert response.status_code == 403
    assert response.data["code"] == "identity_access.act_as_refused"


@pytest.mark.parametrize(
    "value",
    [
        "",
        "abc",
        "1234567890123456",
        "1" * 21,
        "12345678901234567a",
        "１２３４５６７８９０１２３４５６７８",
        " 123456789012345678",
    ],
    ids=["empty", "letters", "16 digits", "21 digits", "a letter", "full-width digits", "a space"],
)
def test_a_member_to_act_for_must_be_a_discord_id(value):
    response = call(Probe, user=a_client(act_as=(service_clients.DISCORD_MEMBER,)), act_as=value)

    assert response.status_code == 400
    assert response.data["code"] == "identity_access.invalid_act_as"


def test_the_error_codes_are_registered():
    codes = registry()

    assert {
        "identity_access.scope_missing",
        "identity_access.act_as_refused",
        "identity_access.invalid_act_as",
        "identity_access.member_not_linked",
    } <= codes.keys()


def test_a_service_user_is_never_staff_and_has_no_user_id():
    client = a_client()

    assert client.pk == f"service:{CLIENT_ID}"
    assert client.is_authenticated and not client.is_staff and not client.is_superuser
    assert not hasattr(client, "user_id")


# ── failed sign-ins ─────────────────────────────────────────────────────────


def test_failed_sign_ins_are_limited_per_caller_before_any_hashing(hashes):
    for _ in range(service_clients.MAX_FAILURES):
        with pytest.raises(service_clients.InvalidCredentials):
            service_clients.authenticate("Not-A-Name", "wrong", ident="203.0.113.7")
    checked = len(hashes)

    with pytest.raises(service_clients.TooManyAttempts) as refused:
        service_clients.authenticate("Not-A-Name", "wrong", ident="203.0.113.7")

    assert len(hashes) == checked  # refused before hashing
    assert 1 <= refused.value.wait <= service_clients.WINDOW_SECONDS
    with pytest.raises(service_clients.InvalidCredentials):
        service_clients.authenticate("Not-A-Name", "wrong", ident="198.51.100.4")  # another caller


def test_failed_sign_ins_are_still_limited_when_the_state_alias_is_down(hashes, state_down, caplog):
    with caplog.at_level(logging.WARNING, logger=service_clients.logger.name):
        for _ in range(service_clients.MAX_FAILURES):
            with pytest.raises(service_clients.InvalidCredentials):
                service_clients.authenticate("Not-A-Name", "wrong", ident="203.0.113.7")

        with pytest.raises(service_clients.TooManyAttempts):
            service_clients.authenticate("Not-A-Name", "wrong", ident="203.0.113.7")

    warnings = [record for record in caplog.records if "state alias is down" in record.getMessage()]
    assert len(warnings) == 1  # once a minute, not once a call


@pytest.fixture
def state_read_only(monkeypatch):
    """A state alias that answers reads but refuses writes, as a full noeviction Redis does."""

    def full(*args, **kwargs):
        raise ConnectionError("OOM command not allowed when used memory > 'maxmemory'")

    for method in ("add", "incr"):
        monkeypatch.setattr(state, method, full)


def test_failed_sign_ins_are_still_limited_when_the_state_alias_refuses_writes(hashes, state_read_only):
    for _ in range(service_clients.MAX_FAILURES):
        with pytest.raises(service_clients.InvalidCredentials):
            service_clients.authenticate("Not-A-Name", "wrong", ident="203.0.113.7")
    checked = len(hashes)

    with pytest.raises(service_clients.TooManyAttempts):
        service_clients.authenticate("Not-A-Name", "wrong", ident="203.0.113.7")
    assert len(hashes) == checked


def test_a_counter_adds_what_it_could_not_write_to_what_the_state_alias_holds(state_read_only, monkeypatch):
    monkeypatch.setattr(service_clients, "time", SimpleNamespace(time=lambda: 600.0, monotonic=time.monotonic))
    state.set("svc:probe:10", 5, 120)  # minute 10: 600 s

    assert service_clients._count("probe", 2) == 7
    assert service_clients._count("probe", 0) == 7


def test_the_failure_limit_answers_429_through_the_view(hashes):
    for _ in range(service_clients.MAX_FAILURES):
        assert call(Probe, authorization="Service Not-A-Name:wrong").status_code == 401

    response = call(Probe, authorization="Service Not-A-Name:wrong")

    assert response.status_code == 429
    assert response.data["code"] == "rate_limited"
    assert "Retry-After" in response


def test_a_long_forwarded_for_header_still_makes_a_short_counter_key(hashes, monkeypatch):
    keys = []
    monkeypatch.setattr(service_clients, "_count", lambda key, amount: keys.append(key) or 0)
    forwarded = "203.0.113.7," * 700  # X-Forwarded-For: the caller's to make as long as it likes

    with pytest.raises(service_clients.InvalidCredentials):
        service_clients.authenticate("Not-A-Name", "wrong", ident=forwarded)

    assert len(set(keys)) == 1
    assert "203.0.113.7" not in keys[0] and len(keys[0]) < 100


def test_a_malformed_client_is_still_hashed_once(hashes):
    with pytest.raises(service_clients.InvalidCredentials):
        service_clients.authenticate("Not-A-Name", "wrong", ident="203.0.113.7")
    with pytest.raises(service_clients.InvalidCredentials):
        service_clients.authenticate("Not-A-Name", "x" * (service_clients.MAX_SECRET + 1), ident="203.0.113.7")

    assert hashes == ["wrong", ""]  # an over-long secret isn't hashed as itself


# ── counters ────────────────────────────────────────────────────────────────


def test_a_counter_adds_and_reads_within_its_minute():
    assert service_clients._count("probe", 0) == 0
    assert service_clients._count("probe", 1) == 1
    assert service_clients._count("probe", 2) == 3
    assert service_clients._count("probe", 0) == 3


def test_the_local_fallback_starts_again_each_minute():
    windows = service_clients._LocalWindows()

    assert windows.add("probe", 1, window=10) == 1
    assert windows.add("probe", 1, window=10) == 2
    assert windows.add("probe", 1, window=11) == 1


def test_reading_the_local_fallback_adds_no_counter():
    windows = service_clients._LocalWindows()

    assert windows.add("probe", 0, window=10) == 0
    assert windows._counts == {}


def test_a_counter_falls_back_to_this_process_when_the_state_alias_is_down(state_down):
    assert service_clients._count("probe", 1) == 1
    assert service_clients._count("probe", 1) == 2
    assert service_clients._count("probe", 0) == 2


def test_spend_raises_past_the_quota():
    service_clients.spend(CLIENT_ID, 1)

    with pytest.raises(service_clients.QuotaExceeded):
        service_clients.spend(CLIENT_ID, 1)


# ── remembered secrets ──────────────────────────────────────────────────────


def test_a_remembered_secret_counts_only_for_its_client_and_hash():
    remembered = service_clients._Remembered()
    remembered.add(CLIENT_ID, "hash-1", "right")

    assert remembered.knows(CLIENT_ID, ["hash-1"], "right")
    assert not remembered.knows(CLIENT_ID, ["hash-1"], "wrong")
    assert not remembered.knows(CLIENT_ID, ["hash-2"], "right")  # the hash it matched is gone
    assert not remembered.knows("another-client", ["hash-1"], "right")


def test_remembered_secrets_are_capped(monkeypatch):
    monkeypatch.setattr(service_clients, "MAX_REMEMBERED", 2)
    remembered = service_clients._Remembered()
    for number in range(3):
        remembered.add(f"client-{number}", "hash", "right")

    assert not remembered.knows("client-0", ["hash"], "right")
    assert remembered.knows("client-2", ["hash"], "right")


def test_remembered_secrets_are_not_the_secrets():
    remembered = service_clients._Remembered()
    remembered.add(CLIENT_ID, "hash-1", "right")

    assert b"right" not in b"".join(remembered._digests.values())
    assert service_clients._Remembered()._digest("right") != remembered._digest("right")  # a key per process


# ── a change's input, checked before the database ───────────────────────────


GOOD = {"scopes": ["probe.read"], "operator": "0b6e4c1e", "reason": "Probe"}


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "Probe"},
        {"name": "-probe"},
        {"name": "p" * 65},
        {"name": None},
        {"scopes": []},
        {"scopes": ["probe"]},
        {"scopes": ["probe.read", "Probe.Write"]},
        {"act_as": ["admin"]},
        {"quota_per_minute": 0},
        {"quota_per_minute": service_clients.MAX_QUOTA + 1},
        {"quota_per_minute": True},
        {"quota_per_minute": "600"},
        {"operator": ""},
        {"operator": "   "},
        {"operator": "x" * (service_clients.MAX_OPERATOR + 1)},
        {"reason": ""},
        {"reason": "x" * (service_clients.MAX_REASON + 1)},
    ],
)
def test_create_refuses_bad_input_before_touching_the_database(changes):
    arguments = {"name": "probe-bot", **GOOD} | changes

    with pytest.raises(ValueError):
        service_clients.create_client(arguments.pop("name"), **arguments)


def test_a_scope_given_as_text_is_one_scope_not_its_letters():
    with pytest.raises(ValueError, match=r"\['probe'\]"):
        service_clients.create_client("probe-bot", scopes="probe", operator="o", reason="r")


@pytest.mark.parametrize("grace_hours", [-1, service_clients.MAX_GRACE_HOURS + 1, True, 1.5])
def test_rotate_refuses_a_bad_grace_period(grace_hours):
    with pytest.raises(ValueError, match="grace period"):
        service_clients.rotate_secret("probe-bot", grace_hours=grace_hours, operator="o", reason="r")


@pytest.mark.parametrize("changes", [{"operator": ""}, {"reason": ""}, {"name": "Probe"}])
def test_rotate_and_disable_need_a_name_an_operator_and_a_reason(changes):
    arguments = {"name": "probe-bot", "operator": "o", "reason": "r"} | changes

    with pytest.raises(ValueError):
        service_clients.rotate_secret(arguments.pop("name"), **arguments)
    arguments = {"name": "probe-bot", "operator": "o", "reason": "r"} | changes
    with pytest.raises(ValueError):
        service_clients.disable_client(arguments.pop("name"), **arguments)


def test_an_issued_secret_is_hidden_from_its_repr():
    issued = service_clients.Issued(client_id=CLIENT_ID, name="probe-bot", secret="s3cret-value")

    assert "s3cret-value" not in repr(issued)


def test_a_malformed_discord_id_names_no_member_without_a_query():
    assert service_clients.member_for_discord_id("not-an-id") is None
