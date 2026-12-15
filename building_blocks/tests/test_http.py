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


# --- review fixes ----------------------------------------------------------------------------


class CookieSettingAdapter(requests.adapters.HTTPAdapter):
    """A transport below Session.send, so requests' own cookie handling runs. Records Cookie headers."""

    def __init__(self):
        super().__init__()
        self.cookie_headers = []

    def send(self, request, **kwargs):
        import http.client
        import io
        from types import SimpleNamespace

        from urllib3 import HTTPResponse

        self.cookie_headers.append(request.headers.get("Cookie"))
        message = http.client.HTTPMessage()
        message["Set-Cookie"] = "sid=user-a-session; Path=/"
        raw = HTTPResponse(
            body=io.BytesIO(b"{}"),
            headers={"Set-Cookie": "sid=user-a-session; Path=/"},
            status=200,
            preload_content=False,
            original_response=SimpleNamespace(msg=message, isclosed=lambda: True),
        )
        return self.build_response(request, raw)


def test_cookies_from_one_call_are_never_sent_on_the_next(env):
    client = env()
    adapter = CookieSettingAdapter()
    del client.session.send  # back to the real Session.send
    client.session.mount("https://", adapter)

    client.post("/v1/login")
    client.get("/v1/me")

    assert adapter.cookie_headers == [None, None]
    assert len(client.session.cookies) == 0


@pytest.mark.parametrize(
    "error", [requests.exceptions.ChunkedEncodingError("reset"), requests.exceptions.ContentDecodingError("bad")]
)
def test_a_body_cut_off_is_a_retried_transport_failure(env, error):
    transport = FakeTransport(error, error, 200)
    client = env(transport=transport)

    assert client.get("/v1/thing").status_code == 200
    assert len(transport.calls) == 3


def test_a_body_cut_off_counts_toward_the_breaker(env):
    error = requests.exceptions.ChunkedEncodingError("reset")
    transport = FakeTransport(error, error)
    client = env(transport=transport, breaker_failures=2, retries=0)

    for _ in range(2):
        with pytest.raises(DependencyUnavailable):
            client.post("/v1/thing")
    with pytest.raises(DependencyUnavailable):
        client.post("/v1/thing")

    assert len(transport.calls) == 2


def test_no_requests_exception_reaches_the_caller(env):
    transport = FakeTransport(requests.exceptions.TooManyRedirects("loop"))
    client = env(transport=transport)

    with pytest.raises(DependencyUnavailable) as raised:
        client.get("/v1/thing")

    assert isinstance(raised.value.__cause__, requests.exceptions.TooManyRedirects)
    assert len(transport.calls) == 1


def test_redirects_are_not_followed_by_default(env):
    seen = []
    client = env()
    client.session.send = lambda request, **kwargs: (
        seen.append(kwargs.get("allow_redirects")) or FakeTransport()(request, **kwargs)
    )

    client.post("/v1/thing")

    assert seen == [False]


@pytest.mark.parametrize("path", ["/../admin", "/v2/../../admin", "/./x", "/a/..", "/a/%2e%2e/b"])
def test_dot_segments_can_not_leave_the_base_path(env, path):
    client = env()

    with pytest.raises(ValueError, match="dot segments"):
        client.get(path)


def test_the_breaker_opening_mid_retry_keeps_the_cause(env):
    transport = FakeTransport(*[requests.ConnectionError("down")] * 10)
    client = env(transport=transport, breaker_failures=2, retries=5)

    with pytest.raises(DependencyUnavailable) as raised:
        client.get("/v1/thing")

    assert isinstance(raised.value.__cause__, requests.ConnectionError)


def test_the_breaker_opening_mid_retry_returns_the_last_server_error(env):
    transport = FakeTransport(*[503] * 10)
    client = env(transport=transport, breaker_failures=2, retries=5)

    assert client.get("/v1/thing").status_code == 503
    assert len(transport.calls) == 2


def test_the_breaker_is_checked_again_after_the_backoff(env, monkeypatch):
    transport = FakeTransport(requests.ConnectionError("down"), 200)
    client = env(transport=transport, breaker_failures=5, retries=2)

    def another_thread_opens_the_breaker(seconds):
        for _ in range(5):
            client.breaker.failed()

    monkeypatch.setattr(http, "_sleep", another_thread_opens_the_breaker)

    with pytest.raises(DependencyUnavailable):
        client.get("/v1/thing")

    assert len(transport.calls) == 1


@pytest.mark.parametrize(
    "key, raw", [("READ_TIMEOUT", "0"), ("CONNECT_TIMEOUT", "-1"), ("BREAKER_RESET", "0"), ("RETRIES", "-1")]
)
def test_config_check_reports_values_out_of_range(env, key, raw):
    http.declare_client("partner")

    problems = config.problems(source={f"HTTP_PARTNER_{key}": raw}.get, env="local")

    assert any(f"HTTP_PARTNER_{key}" in problem for problem in problems), problems


# --- the request deadline (issue 0033) ---------------------------------------------------------


class DeadlineClock:
    """building_blocks.request_deadline's clocks, moved by hand."""

    def __init__(self):
        self.now = 500.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.now


@pytest.fixture
def deadline(monkeypatch):
    """Runs the test as inside a request; ``deadline(left, stoppable=...)`` sets its time left."""
    from building_blocks import request_deadline

    clock = DeadlineClock()
    monkeypatch.setattr(request_deadline, "time", clock)
    tokens = []

    def start(left, *, stoppable=True):
        state = request_deadline._Budget(ends_at=clock.now + left, stoppable=stoppable)
        tokens.append(request_deadline._budget.set(state))
        return state

    start.clock = clock
    yield start
    for token in reversed(tokens):
        request_deadline._budget.reset(token)


def test_a_read_in_a_request_that_can_be_stopped_gets_no_more_than_the_time_left(env, deadline):
    transport = FakeTransport()
    client = env(transport=transport)
    deadline(1.5)

    client.get("/v1/status")

    assert transport.calls[0][2] == (1.5, 1.5)


def test_a_read_with_more_time_left_keeps_the_clients_timeouts(env, deadline):
    transport = FakeTransport()
    client = env(transport=transport)
    deadline(30)

    client.get("/v1/status")

    assert transport.calls[0][2] == (2, 5)


def test_a_read_with_no_time_left_is_never_sent(env, deadline):
    from building_blocks.request_deadline import RequestStopped

    transport = FakeTransport()
    client = env(transport=transport)
    deadline(0)

    with pytest.raises(RequestStopped):
        client.get("/v1/status")

    assert transport.calls == []


def test_a_shortened_read_that_times_out_stops_the_request_and_counts_no_failure(env, deadline):
    from building_blocks.request_deadline import RequestStopped

    transport = FakeTransport(requests.ReadTimeout("slow"), 200)
    client = env(transport=transport, breaker_failures=1, retries=2)
    deadline(1.5)

    def the_time_runs_out():
        deadline.clock.now += 1.5

    transport.during_send = the_time_runs_out

    with pytest.raises(RequestStopped):
        client.get("/v1/status")

    assert len(transport.calls) == 1
    assert not client.breaker.is_open


@pytest.mark.parametrize(
    "error",
    [
        # requests raises ConnectionError, not Timeout, when a read of the body times out.
        requests.ConnectionError("Read timed out."),
        requests.exceptions.ChunkedEncodingError("cut off"),
    ],
)
def test_any_transport_error_once_the_shortened_time_is_spent_stops_and_counts_no_failure(env, deadline, error):
    from building_blocks.request_deadline import RequestStopped

    transport = FakeTransport(error, 200)
    client = env(transport=transport, breaker_failures=1, retries=2)
    deadline(1.5)

    def the_time_runs_out():
        deadline.clock.now += 1.5

    transport.during_send = the_time_runs_out

    with pytest.raises(RequestStopped):
        client.get("/v1/status")

    assert len(transport.calls) == 1
    assert not client.breaker.is_open


def test_a_timeout_with_time_still_left_is_an_ordinary_failure_and_is_retried(env, deadline):
    transport = FakeTransport(requests.ReadTimeout("slow"), 200)
    client = env(transport=transport, retries=2)
    deadline(1.5)

    assert client.get("/v1/status").status_code == 200
    assert len(transport.calls) == 2


def test_a_stopped_trial_call_frees_the_breaker_for_the_next_trial(env, deadline):
    from building_blocks import request_deadline
    from building_blocks.request_deadline import RequestStopped

    transport = FakeTransport(requests.ConnectionError(), 200)
    client = env(transport=transport, breaker_failures=1, breaker_reset=30, retries=0)
    with pytest.raises(DependencyUnavailable):
        client.post("/v1/thing")
    env.clock.now += 31
    token = request_deadline._budget.set(request_deadline._Budget(ends_at=deadline.clock.now, stoppable=True))
    try:
        with pytest.raises(RequestStopped):
            client.get("/v1/thing")
    finally:
        request_deadline._budget.reset(token)

    assert client.get("/v1/thing").status_code == 200


def test_the_backoff_is_no_longer_than_the_time_left(env, deadline):
    transport = FakeTransport(requests.ConnectionError(), 200)
    client = env(transport=transport, retries=2)
    deadline(0.1)

    client.get("/v1/status")

    assert env.sleeps == [pytest.approx(0.1)]


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_any_other_method_keeps_its_timeouts_and_the_request_then_runs_to_the_end(env, deadline, method):
    from building_blocks import request_deadline

    transport = FakeTransport()
    client = env(transport=transport)
    state = deadline(1.0)

    getattr(client, method)("/v1/thing")

    assert transport.calls[0][2] == (2, 5)
    assert state.changed is True
    assert request_deadline.time_to_stop() is None
