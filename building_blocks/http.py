"""The outbound HTTP client: timeouts, bounded retries and a circuit breaker (issue 0022, ADR-006).

Every call to another service goes through a named client, so a slow or failing service can't hold
every request thread (docs/architecture/11-reliability-and-observability.md). Declare every
production client in mulearnbackend/http_clients.py, which settings.py imports before it checks the
configuration, then get it where it is used:

    declare_client("futuremug", base_url="https://api.futuremug.example")   # in http_clients.py

    response = get_client("futuremug").post("/v1/sso", json=payload)

Each client's settings are typed configuration (ADR-048), so startup and `manage.py config_check`
check them:

    HTTP_<NAME>_BASE_URL          the URL paths are relative to (empty: callers pass absolute URLs)
    HTTP_<NAME>_CONNECT_TIMEOUT   seconds, default 2
    HTTP_<NAME>_READ_TIMEOUT      seconds, default 5
    HTTP_<NAME>_RETRIES           retries after the first attempt, default 2; idempotent methods only
    HTTP_<NAME>_BREAKER_FAILURES  failures in a row that open the breaker, default 5
    HTTP_<NAME>_BREAKER_RESET     seconds the breaker stays open before one trial call, default 30

Behaviour:
- Every call has a (connect, read) timeout; a caller can shorten it, never remove it. The timeouts
  apply to each attempt and each socket read, so they are not a total deadline.
- Paths are relative to the base URL and can't hold `.` or `..` segments. Redirects aren't followed
  unless the caller passes allow_redirects=True (a redirect can lead off the base URL).
- Cookies are never kept: the client is shared by every request in the process, so one call's
  cookies must not ride along on another's.
- A connection failure, a timeout, a body cut off mid-way or a 5xx response is a failure. GET, HEAD,
  OPTIONS, PUT and DELETE are retried after a failure, with jittered exponential backoff; POST and
  PATCH never are.
- A transport failure that is out of retries raises DependencyUnavailable, chained to the requests
  error; so does any other requests error, so callers never handle requests' exceptions. A 5xx
  response is returned after the last attempt, for the caller to handle like any other response.
- After BREAKER_FAILURES failures in a row the breaker opens: calls raise DependencyUnavailable at
  once, without touching the network. After BREAKER_RESET seconds one trial call goes through (other
  calls still fail fast); its success closes the breaker and its failure opens it again.
- The breaker lives in the process: each worker process has its own.
- Inside a request with a deadline (building_blocks/request_deadline.py, issue 0033):
  - a GET, HEAD or OPTIONS call in a request that can still be stopped gets no more than the time
    left, and its backoff sleeps are no longer than the time left either;
  - when that shortened timeout runs out, the request is stopped (RequestStopped). That doesn't
    count as a breaker failure, because the request's deadline ran out, not the service;
  - any other method may make the other service act, so from that call on the request runs to
    the end and is never stopped.

Only this module may import requests or httpx in new code (an import-linter contract).
"""

import random
import re
import threading
import time
from http.cookiejar import DefaultCookiePolicy
from urllib.parse import unquote, urlsplit

import requests

from building_blocks import config, request_deadline
from building_blocks.config import URL, Setting
from building_blocks.errors import DependencyUnavailable

IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
# Methods that only read: the request deadline may shorten them. Every other method may change
# something in the other service.
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Failures of the connection itself: retried for idempotent methods, and counted by the breaker.
TRANSPORT_ERRORS = (
    requests.ConnectionError,
    requests.Timeout,
    requests.exceptions.ChunkedEncodingError,
    requests.exceptions.ContentDecodingError,
)
# Backoff before retry n (1-based) is a random share of BACKOFF_BASE * 2**(n-1), at most BACKOFF_CAP.
BACKOFF_BASE = 0.2
BACKOFF_CAP = 2.0
# key: (type, default, minimum)
SETTINGS = {
    "BASE_URL": (URL, "", None),
    "CONNECT_TIMEOUT": (int, 2, 1),
    "READ_TIMEOUT": (int, 5, 1),
    "RETRIES": (int, 2, 0),
    "BREAKER_FAILURES": (int, 5, 1),
    "BREAKER_RESET": (int, 30, 1),
}
NAME = re.compile(r"^[a-z][a-z0-9_]*$")

# Seams for tests.
_monotonic = time.monotonic
_sleep = time.sleep
_random = random.random

_clients: dict[str, "Client"] = {}
_clients_lock = threading.Lock()


def _setting_name(name: str, key: str) -> str:
    return f"HTTP_{name.upper()}_{key}"


def declare_client(name: str, *, base_url: str = "", required_in: frozenset = frozenset()) -> None:
    """Declare client ``name`` and its settings. ``required_in`` names environments that must set its base URL."""
    if not NAME.fullmatch(name):
        raise ValueError(f"HTTP client name {name!r} must be a lowercase identifier, for example futuremug.")
    for key, (kind, default, minimum) in SETTINGS.items():
        if key == "BASE_URL":
            config.declare(Setting(_setting_name(name, key), kind, default=base_url, required_in=required_in))
        else:
            config.declare(Setting(_setting_name(name, key), kind, default=default, minimum=minimum))


def get_client(name: str) -> "Client":
    """The process's client for ``name``, built from its settings on first use."""
    with _clients_lock:
        client = _clients.get(name)
        if client is None:
            client = _clients[name] = Client(name, **_read_settings(name))
        return client


def _read_settings(name: str) -> dict:
    declared = config.declared()
    if _setting_name(name, "BASE_URL") not in declared:
        raise LookupError(f"No HTTP client named {name!r}: declare it with declare_client({name!r}, ...) first.")
    # config.get parses each value and raises ConfigError for one out of range.
    return {key.lower(): config.get(_setting_name(name, key)) for key in SETTINGS}


class CircuitBreaker:
    """Closed, open or half-open, shared by every thread using one client."""

    def __init__(self, failures: int, reset: int):
        self.threshold = failures
        self.reset = reset
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_at: float | None = None
        self._trial_running = False

    def acquire(self) -> bool:
        """Whether a call may go out; True for the half-open trial too. Raises DependencyUnavailable if not."""
        with self._lock:
            if self._opened_at is None:
                return False
            if self._trial_running or _monotonic() - self._opened_at < self.reset:
                raise DependencyUnavailable()
            self._trial_running = True
            return True

    def succeeded(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = None
            self._trial_running = False

    def failed(self) -> None:
        with self._lock:
            self._trial_running = False
            if self._opened_at is not None:
                # A failed trial: open again for another reset.
                self._opened_at = _monotonic()
                return
            self._failures += 1
            if self._failures >= self.threshold:
                self._opened_at = _monotonic()

    def abandoned(self) -> None:
        """The trial ended with neither a response nor a transport failure: let the next trial run."""
        with self._lock:
            self._trial_running = False

    @property
    def is_open(self) -> bool:
        with self._lock:
            return self._opened_at is not None


class Client:
    """A requests.Session with the client's timeouts, retries and breaker."""

    def __init__(
        self,
        name: str,
        *,
        base_url: str,
        connect_timeout: int,
        read_timeout: int,
        retries: int,
        breaker_failures: int,
        breaker_reset: int,
    ):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.timeout = (connect_timeout, read_timeout)
        self.retries = retries
        self.breaker = CircuitBreaker(breaker_failures, breaker_reset)
        self.session = requests.Session()
        # Never keep cookies: the session is shared by every request in the process.
        self.session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))

    def _url(self, path: str) -> str:
        absolute = bool(urlsplit(path).scheme)
        if self.base_url:
            if absolute or not path.startswith("/"):
                raise ValueError(
                    f"HTTP client {self.name!r} takes paths relative to the client's base_url, "
                    f"starting with '/', not {path!r}."
                )
            segments = unquote(urlsplit(path).path).split("/")
            if any(segment in (".", "..") for segment in segments):
                raise ValueError(f"HTTP client {self.name!r} refuses paths with dot segments, like {path!r}.")
            return self.base_url + path
        if not absolute:
            raise ValueError(f"HTTP client {self.name!r} has no base_url, so it needs an absolute URL, not {path!r}.")
        return path

    def _timeout(self, requested):
        """The client's timeout, or a shorter one the caller asked for; never none."""
        if requested is None:
            return self.timeout
        if isinstance(requested, (int, float)):
            requested = (requested, requested)
        connect, read = requested
        return (
            min(connect, self.timeout[0]) if connect else self.timeout[0],
            min(read, self.timeout[1]) if read else self.timeout[1],
        )

    def request(self, method: str, path: str, **kwargs) -> requests.Response:
        method = method.upper()
        url = self._url(path)
        timeout = self._timeout(kwargs.pop("timeout", None))
        reads_only = method in READ_METHODS
        if not reads_only:
            # The other service may act on this call: from here the request runs to the end.
            request_deadline.changed_something()
        kwargs.setdefault("allow_redirects", False)
        is_trial = self.breaker.acquire()
        attempts = 1 if is_trial or method not in IDEMPOTENT_METHODS else 1 + self.retries
        last_error: BaseException | None = None
        last_response: requests.Response | None = None
        for attempt in range(1, attempts + 1):
            if attempt > 1:
                # A failure, here or in another thread, may have opened the breaker: stop retrying into
                # it. Check before and after the backoff.
                stopped = self._stop_if_open(last_error, last_response)
                if stopped is None:
                    delay = _random() * min(BACKOFF_CAP, BACKOFF_BASE * 2 ** (attempt - 2))
                    left = request_deadline.time_to_stop() if reads_only else None
                    _sleep(delay if left is None else max(0.0, min(delay, left)))
                    stopped = self._stop_if_open(last_error, last_response)
                if stopped is not None:
                    return stopped
            try:
                # Raises RequestStopped, before anything is sent, when a stoppable request has no time left.
                attempt_timeout = request_deadline.read_timeout(timeout) if reads_only else timeout
                response = self.session.request(method, url, timeout=attempt_timeout, **kwargs)
            except TRANSPORT_ERRORS as error:
                left = request_deadline.time_to_stop()
                if attempt_timeout != timeout and left is not None and left <= 0:
                    # The call ran out of the time this request had left. Any transport error then
                    # counts as the deadline's, not the service's: requests raises ConnectionError,
                    # not Timeout, when a read of the body times out. Stop, and count no failure.
                    if is_trial:
                        self.breaker.abandoned()
                    raise request_deadline.RequestStopped() from error
                self.breaker.failed()
                last_error, last_response = error, None
                if attempt == attempts:
                    raise DependencyUnavailable() from error
                continue
            except requests.RequestException as error:
                # Not the dependency failing (too many redirects, an invalid URL or header): no retry,
                # not counted, but never a requests exception for the caller.
                if is_trial:
                    self.breaker.abandoned()
                raise DependencyUnavailable() from error
            except BaseException:
                if is_trial:
                    self.breaker.abandoned()
                raise
            if response.status_code >= 500:
                self.breaker.failed()
                last_error, last_response = None, response
                if attempt < attempts:
                    continue
                return response
            self.breaker.succeeded()
            return response
        raise AssertionError("unreachable")  # pragma: no cover

    def _stop_if_open(self, last_error, last_response):
        """When the breaker is open: the last 5xx response to return, or DependencyUnavailable raised."""
        if not self.breaker.is_open:
            return None
        if last_response is not None:
            return last_response
        raise DependencyUnavailable() from last_error

    def get(self, path: str, **kwargs) -> requests.Response:
        return self.request("GET", path, **kwargs)

    def head(self, path: str, **kwargs) -> requests.Response:
        return self.request("HEAD", path, **kwargs)

    def post(self, path: str, **kwargs) -> requests.Response:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs) -> requests.Response:
        return self.request("PUT", path, **kwargs)

    def patch(self, path: str, **kwargs) -> requests.Response:
        return self.request("PATCH", path, **kwargs)

    def delete(self, path: str, **kwargs) -> requests.Response:
        return self.request("DELETE", path, **kwargs)
