"""building_blocks.http (issue 0022): timeouts, bounded retries for idempotent calls, a circuit breaker.

Every test uses a fake transport: the client's session.send is replaced, so nothing touches the network.
"""

import pytest
import requests

from building_blocks import config, http
from building_blocks.errors import DependencyUnavailable

BASE = "https://partner.example"


class FakeTransport:
    """Stands in for requests.Session.send. Each queued item is a status code or an exception to raise."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []
        self.during_send = None

    def __call__(self, request, **kwargs):
        self.calls.append((request.method, request.url, kwargs.get("timeout")))
        if self.during_send:
            self.during_send()
        outcome = self.outcomes.pop(0) if self.outcomes else 200
        if isinstance(outcome, BaseException):
            raise outcome
        response = requests.Response()
        response.status_code = outcome
        response._content = b"{}"
        response.request = request
        response.url = request.url
        return response


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def env(monkeypatch):
    """A clean config registry and client cache, a controllable clock, and no real sleeping."""
    monkeypatch.setattr(config, "_declared", {})
    monkeypatch.setattr(http, "_clients", {})
    clock = Clock()
    sleeps = []
    monkeypatch.setattr(http, "_monotonic", clock)
    monkeypatch.setattr(http, "_sleep", sleeps.append)
    monkeypatch.setattr(http, "_random", lambda: 1.0)

    def client(name="partner", transport=None, **settings):
        http.declare_client(name, base_url=BASE)
        for key, value in settings.items():
            monkeypatch.setenv(f"HTTP_{name.upper()}_{key.upper()}", str(value))
        made = http.get_client(name)
        made.session.send = transport or FakeTransport()
        return made

    client.clock = clock
    client.sleeps = sleeps
    return client


# --- timeouts and URLs -------------------------------------------------------------------------


def test_default_timeouts_are_passed_on_every_call(env):
    transport = FakeTransport()
    client = env(transport=transport)

    client.get("/v1/status")

    assert transport.calls == [("GET", f"{BASE}/v1/status", (2, 5))]


def test_timeouts_come_from_config(env):
    transport = FakeTransport()
    client = env(transport=transport, connect_timeout=3, read_timeout=7)

    client.post("/v1/sso", json={"a": 1})

    assert transport.calls[0][2] == (3, 7)


def test_a_caller_cannot_drop_the_timeout(env):
    transport = FakeTransport()
    client = env(transport=transport)

    client.get("/v1/status", timeout=None)

    assert transport.calls[0][2] == (2, 5)


def test_paths_must_be_relative_to_the_base_url(env):
    client = env()

    with pytest.raises(ValueError, match="relative to the client's base_url"):
        client.get("https://elsewhere.example/steal")


def test_a_client_without_a_base_url_takes_absolute_urls(env, monkeypatch):
    transport = FakeTransport()
    http.declare_client("hooks")
    client = http.get_client("hooks")
    client.session.send = transport

    client.get("https://hooks.example/ping")

    assert transport.calls[0][1] == "https://hooks.example/ping"


# --- retries ---------------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE", "HEAD", "OPTIONS"])
def test_idempotent_methods_retry_a_connection_failure(env, method):
    transport = FakeTransport(requests.ConnectionError("down"), requests.ConnectionError("down"), 200)
    client = env(transport=transport)

    response = client.request(method, "/v1/thing")

    assert response.status_code == 200
    assert len(transport.calls) == 3


@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_post_and_patch_are_never_retried(env, method):
    transport = FakeTransport(requests.ConnectionError("down"), 200)
    client = env(transport=transport)

    with pytest.raises(DependencyUnavailable):
        client.request(method, "/v1/thing")

    assert len(transport.calls) == 1


def test_retries_are_bounded_and_then_the_failure_is_dependency_unavailable(env):
    transport = FakeTransport(*[requests.Timeout("slow")] * 10)
    client = env(transport=transport, retries=2)

    with pytest.raises(DependencyUnavailable) as raised:
        client.get("/v1/thing")

    assert len(transport.calls) == 3
    assert isinstance(raised.value.__cause__, requests.Timeout)


def test_a_server_error_on_get_is_retried_and_the_last_response_returned(env):
    transport = FakeTransport(503, 502, 504)
    client = env(transport=transport)

    response = client.get("/v1/thing")

    assert response.status_code == 504
    assert len(transport.calls) == 3


def test_a_server_error_on_post_is_returned_without_a_retry(env):
    transport = FakeTransport(503)
    client = env(transport=transport)

    response = client.post("/v1/thing")

    assert response.status_code == 503
    assert len(transport.calls) == 1


def test_a_client_error_is_neither_retried_nor_a_breaker_failure(env):
    transport = FakeTransport(*[404] * 10)
    client = env(transport=transport, breaker_failures=2)

    for _ in range(5):
        assert client.get("/v1/missing").status_code == 404

    assert len(transport.calls) == 5


def test_backoff_is_jittered_and_grows(env, monkeypatch):
    transport = FakeTransport(requests.ConnectionError(), requests.ConnectionError(), 200)
    client = env(transport=transport)
    monkeypatch.setattr(http, "_random", lambda: 0.5)

    client.get("/v1/thing")

    assert env.sleeps == [pytest.approx(0.5 * 0.2), pytest.approx(0.5 * 0.4)]


def test_retries_zero_means_one_attempt(env):
    transport = FakeTransport(requests.ConnectionError(), 200)
    client = env(transport=transport, retries=0)

    with pytest.raises(DependencyUnavailable):
        client.get("/v1/thing")

    assert len(transport.calls) == 1


# --- circuit breaker -------------------------------------------------------------------------


def test_the_breaker_opens_after_n_failures_and_then_fails_fast(env):
    transport = FakeTransport(*[requests.ConnectionError()] * 5)
    client = env(transport=transport, breaker_failures=5, retries=0)

    for _ in range(5):
        with pytest.raises(DependencyUnavailable):
            client.post("/v1/thing")
    with pytest.raises(DependencyUnavailable):
        client.get("/v1/thing")

    assert len(transport.calls) == 5


def test_server_errors_count_as_breaker_failures(env):
    transport = FakeTransport(500, 500)
    client = env(transport=transport, breaker_failures=2)

    client.post("/v1/a")
    client.post("/v1/b")
    with pytest.raises(DependencyUnavailable):
        client.post("/v1/c")

    assert len(transport.calls) == 2


def test_a_success_resets_the_failure_count(env):
    transport = FakeTransport(*([requests.ConnectionError()] * 4 + [200] + [requests.ConnectionError()] * 4))
    client = env(transport=transport, breaker_failures=5, retries=0)

    for _ in range(9):
        try:
            client.post("/v1/thing")
        except DependencyUnavailable:
            pass

    assert len(transport.calls) == 9


def test_the_breaker_opening_mid_retry_stops_the_retries(env):
    transport = FakeTransport(*[requests.ConnectionError()] * 10)
    client = env(transport=transport, breaker_failures=2, retries=5)

    with pytest.raises(DependencyUnavailable):
        client.get("/v1/thing")

    assert len(transport.calls) == 2


def test_after_the_reset_one_trial_call_goes_through_and_a_success_closes_it(env):
    transport = FakeTransport(*[requests.ConnectionError()] * 2)
    client = env(transport=transport, breaker_failures=2, breaker_reset=30, retries=0)
    for _ in range(2):
        with pytest.raises(DependencyUnavailable):
            client.post("/v1/thing")

    env.clock.now += 29
    with pytest.raises(DependencyUnavailable):
        client.get("/v1/thing")
    assert len(transport.calls) == 2

    env.clock.now += 1
    assert client.get("/v1/thing").status_code == 200
    assert client.get("/v1/thing").status_code == 200
    assert len(transport.calls) == 4


def test_a_failed_trial_opens_the_breaker_again_for_another_reset(env):
    transport = FakeTransport(*[requests.ConnectionError()] * 3)
    client = env(transport=transport, breaker_failures=2, breaker_reset=30, retries=0)
    for _ in range(2):
        with pytest.raises(DependencyUnavailable):
            client.post("/v1/thing")
    env.clock.now += 30

    with pytest.raises(DependencyUnavailable):
        client.get("/v1/thing")
    assert len(transport.calls) == 3
    env.clock.now += 29
    with pytest.raises(DependencyUnavailable):
        client.get("/v1/thing")

    assert len(transport.calls) == 3


def test_a_trial_retries_nothing(env):
    transport = FakeTransport(*[requests.ConnectionError()] * 5)
    client = env(transport=transport, breaker_failures=1, breaker_reset=30, retries=3)
    with pytest.raises(DependencyUnavailable):
        client.get("/v1/thing")
    env.clock.now += 30

    with pytest.raises(DependencyUnavailable):
        client.get("/v1/thing")

    assert len(transport.calls) == 2


def test_only_one_trial_call_at_a_time(env):
    transport = FakeTransport(*[requests.ConnectionError()] * 2)
    client = env(transport=transport, breaker_failures=2, breaker_reset=30, retries=0)
    for _ in range(2):
        with pytest.raises(DependencyUnavailable):
            client.post("/v1/thing")
    env.clock.now += 30
    blocked = []

    def another_call_while_the_trial_runs():
        transport.during_send = None
        try:
            client.get("/v1/other")
        except DependencyUnavailable:
            blocked.append(True)

    transport.during_send = another_call_while_the_trial_runs
    assert client.get("/v1/thing").status_code == 200

    assert blocked == [True]
    assert len(transport.calls) == 3


def test_a_trial_that_raises_something_unexpected_still_frees_the_breaker(env):
    transport = FakeTransport(requests.ConnectionError(), ValueError("bug in a caller's hook"))
    client = env(transport=transport, breaker_failures=1, breaker_reset=30, retries=0)
    with pytest.raises(DependencyUnavailable):
        client.post("/v1/thing")
    env.clock.now += 30

    with pytest.raises(ValueError):
        client.get("/v1/thing")
    env.clock.now += 30

    assert client.get("/v1/thing").status_code == 200


# --- the registry ----------------------------------------------------------------------------


def test_one_client_per_name(env):
    first = env()

    assert http.get_client("partner") is first


def test_an_undeclared_client_is_an_error(env):
    with pytest.raises(LookupError, match="declare_client"):
        http.get_client("nobody")


@pytest.mark.parametrize("name", ["", "Partner", "2fa", "a-b", "a b"])
def test_client_names_are_lowercase_identifiers(env, name):
    with pytest.raises(ValueError):
        http.declare_client(name)


def test_declaring_a_client_declares_its_settings_with_the_documented_defaults(env):
    http.declare_client("partner")

    declared = config.declared()
    assert {name: setting.default for name, setting in declared.items()} == {
        "HTTP_PARTNER_BASE_URL": "",
        "HTTP_PARTNER_CONNECT_TIMEOUT": 2,
        "HTTP_PARTNER_READ_TIMEOUT": 5,
        "HTTP_PARTNER_RETRIES": 2,
        "HTTP_PARTNER_BREAKER_FAILURES": 5,
        "HTTP_PARTNER_BREAKER_RESET": 30,
    }


def test_negative_or_zero_settings_are_refused(env, monkeypatch):
    http.declare_client("partner")
    monkeypatch.setenv("HTTP_PARTNER_READ_TIMEOUT", "0")

    with pytest.raises(config.ConfigError, match="HTTP_PARTNER_READ_TIMEOUT"):
        http.get_client("partner")
