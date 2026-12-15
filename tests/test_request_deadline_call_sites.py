"""Legacy outbound calls under the request deadline (issue 0033, building_blocks/request_deadline.py).

Each call site picks the rule that is safe for it:
- the auth proxies pass the auth server's answer straight back: pass_through_timeout();
- QSeverse's and devfolio's GET proxies, and external_json_request's GETs, only read:
  read_timeout();
- an outbound POST keeps its timeout, because the other service may already have acted on it.

When a shortened call fails because the request's time ran out, the request answers the deadline's
503, which a client retries, not the view's own error for the call, which looks final.

No database and no network: requests and the models are replaced in each module.
"""

import json
from unittest import mock

import pytest
from django.test import RequestFactory, override_settings
from rest_framework.test import APIRequestFactory

from api.auth import auth_views
from api.common import common_views
from api.dashboard.profile import profile_view
from api.integrations.qseverse import qseverse_views
from building_blocks import request_deadline
from building_blocks.request_deadline import RequestDeadlineMiddleware, RequestStopped
from utils import utils
from utils.utils import EXTERNAL_REQUEST_TIMEOUT, external_json_request

WALL = 1_765_800_000.0


class FakeTime:
    def __init__(self):
        self.now = 1000.0
        self.wall = WALL

    def monotonic(self):
        return self.now

    def time(self):
        return self.wall


@pytest.fixture
def clock(monkeypatch):
    clock = FakeTime()
    monkeypatch.setattr(request_deadline, "time", clock)
    return clock


@pytest.fixture
def inside(clock):
    """``inside(left, stoppable=...)``: run the rest of the test as inside a request."""
    tokens = []

    def start(left, *, stoppable=True):
        tokens.append(
            request_deadline._budget.set(request_deadline._Budget(ends_at=clock.now + left, stoppable=stoppable))
        )

    yield start
    for token in reversed(tokens):
        request_deadline._budget.reset(token)


def sign_in(stack, waited=0):
    request = APIRequestFactory().post(
        "/api/v1/auth/user-authentication/",
        {"emailOrMuid": "a@b.c", "password": "x"},
        format="json",
        HTTP_X_REQUEST_START=f"t={WALL - waited:.3f}",
    )
    return stack(request)


def auth_stack():
    with override_settings(REQUEST_DEADLINES=True):
        return RequestDeadlineMiddleware(auth_views.UserAuthenticationProxyAPI.as_view())


def runs_out_then(clock, error):
    """A requests call that takes all the time it was given, then fails with ``error``."""

    def call(*args, **kwargs):
        timeout = kwargs["timeout"]
        clock.now += max(timeout) if isinstance(timeout, tuple) else timeout
        raise error

    return call


def deadline_503(response):
    return response.status_code == 503 and json.loads(response.content)["code"] == "platform.deadline_exceeded"


def answer(payload, status=200):
    response = mock.Mock(status_code=status, content=json.dumps(payload).encode())
    response.json.return_value = payload
    response.raise_for_status.return_value = None
    return response


# The auth proxies: the answer goes straight back to the client.


def test_a_sign_in_waits_for_the_auth_server_no_longer_than_the_requests_time_left(clock):
    """Greptile's case on PR #3583: a 12 s sign-in must not outlive nginx's 10 s."""
    sent = []

    def post(url, **kwargs):
        sent.append(kwargs["timeout"])
        return answer({"hasError": False, "response": {"accessToken": "a"}})

    with override_settings(REQUEST_DEADLINES=True):
        stack = RequestDeadlineMiddleware(auth_views.UserAuthenticationProxyAPI.as_view())
    request = APIRequestFactory().post(
        "/api/v1/auth/user-authentication/",
        {"emailOrMuid": "a@b.c", "password": "x"},
        format="json",
        HTTP_X_REQUEST_START=f"t={WALL - 7:.3f}",
    )
    with mock.patch.object(auth_views.requests, "post", side_effect=post):
        response = stack(request)

    assert response.status_code == 200
    assert sent == [(2, 2)]  # 9 s, less the 7 s it waited for a thread


def test_a_sign_in_that_waited_past_its_deadline_never_reaches_the_auth_server(clock):
    with mock.patch.object(auth_views.requests, "post") as post:
        response = sign_in(auth_stack(), waited=12)

    assert deadline_503(response)
    post.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [
        auth_views.requests.exceptions.ReadTimeout("slow"),
        auth_views.requests.exceptions.ConnectionError("Read timed out."),
    ],
)
def test_a_sign_in_whose_time_runs_out_at_the_auth_server_answers_the_deadlines_503(clock, error):
    """Not 400 "Authentication server timeout", which looks final: nginx would have sent a 504."""
    with mock.patch.object(auth_views.requests, "post", side_effect=runs_out_then(clock, error)):
        response = sign_in(auth_stack(), waited=7)

    assert deadline_503(response)


def test_an_auth_server_timeout_with_time_left_keeps_its_own_answer(clock):
    with mock.patch.object(auth_views.requests, "post", side_effect=auth_views.requests.exceptions.ReadTimeout("slow")):
        response = sign_in(auth_stack(), waited=1)

    assert response.status_code == 400
    assert response.data["message"]["general"] == ["Authentication server timeout"]


def test_without_request_deadlines_the_auth_proxy_keeps_its_timeout():
    with mock.patch.object(auth_views.requests, "post", return_value=answer({"hasError": False})) as post:
        auth_views._forward_to_auth("/api/v1/auth/user-authentication/", {}, "failed")

    assert post.call_args.kwargs["timeout"] == auth_views.AUTH_PROXY_TIMEOUT


# Reads.


def test_external_json_request_gives_a_get_no_more_than_the_time_left(inside):
    inside(3)
    with mock.patch.object(utils.requests, "request", return_value=answer({"ok": 1})) as call:
        external_json_request("get", "https://partner.invalid", "Partner")

    assert call.call_args.kwargs["timeout"] == (3, 3)


def test_external_json_request_keeps_a_posts_timeout(inside):
    inside(3)
    with mock.patch.object(utils.requests, "request", return_value=answer({"ok": 1})) as call:
        external_json_request("post", "https://partner.invalid", "Partner")

    assert call.call_args.kwargs["timeout"] == EXTERNAL_REQUEST_TIMEOUT


def stop_time_at_the_call(*args, **kwargs):
    """A requests call that records whether the request could still be stopped when it was made."""
    stop_time_at_the_call.seen = request_deadline.time_to_stop()
    return answer({"ok": 1})


def test_external_json_request_runs_a_post_to_the_end_from_before_it_is_sent(inside):
    """The other service may act on a POST: the request must not be stopped after it, in a GET view too."""
    inside(3)
    with mock.patch.object(utils.requests, "request", side_effect=stop_time_at_the_call):
        external_json_request("post", "https://partner.invalid", "Partner")

    assert stop_time_at_the_call.seen is None
    assert request_deadline.time_to_stop() is None


def test_external_json_request_leaves_a_get_stoppable(inside):
    inside(3)
    with mock.patch.object(utils.requests, "request", side_effect=stop_time_at_the_call):
        external_json_request("get", "https://partner.invalid", "Partner")

    assert stop_time_at_the_call.seen is not None


def test_the_discord_code_exchange_runs_to_the_end_from_before_it_is_sent(inside, monkeypatch):
    """The code works once: a GET stopped after Discord used it could never connect the account."""
    from api.register import register_views

    monkeypatch.setattr(register_views.JWTUtils, "is_jwt_authenticated", staticmethod(lambda request: True))
    monkeypatch.setattr(register_views.JWTUtils, "fetch_user_id", staticmethod(lambda request: "u1"))
    inside(3)
    request = RequestFactory().get("/api/v1/register/connect-discord/", {"code": "once"})
    seen = []

    def exchange(*args, **kwargs):
        seen.append(request_deadline.time_to_stop())
        return answer({"error": "invalid_grant"}, status=400)

    with mock.patch.object(register_views.requests, "post", side_effect=exchange):
        response = register_views.ConnectDiscordAPI().get(request)

    assert seen == [None]
    assert "Failed to get access token" in response.data["message"]["general"][0]


def test_external_json_request_with_no_time_left_stops_the_request(inside):
    inside(0)
    with mock.patch.object(utils.requests, "request") as call, pytest.raises(RequestStopped):
        external_json_request("get", "https://partner.invalid", "Partner")

    call.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [utils.requests.exceptions.ReadTimeout("slow"), utils.requests.exceptions.ConnectionError("Read timed out.")],
)
def test_external_json_request_whose_get_runs_out_of_time_stops_the_request(inside, clock, error):
    inside(3)
    with mock.patch.object(utils.requests, "request", side_effect=runs_out_then(clock, error)):
        with pytest.raises(RequestStopped):
            external_json_request("get", "https://partner.invalid", "Partner")


def test_external_json_request_whose_post_times_out_keeps_its_own_answer(inside, clock):
    """The POST's timeout wasn't shortened, so the failure is the service's, not the deadline's."""
    inside(3)
    error = utils.requests.exceptions.ReadTimeout("slow")
    with mock.patch.object(utils.requests, "request", side_effect=runs_out_then(clock, error)):
        response, failure = external_json_request("post", "https://partner.invalid", "Partner")

    assert response is None
    assert "did not respond in time" in failure.data["message"]["general"][0]


def test_qseverse_proxies_read_with_no_more_than_the_time_left(inside):
    inside(3)
    with mock.patch.object(qseverse_views.requests, "get", return_value=answer({"users": []})) as get:
        response = qseverse_views.GetAllConnectedUsersView.as_view()(RequestFactory().get("/x/"))

    assert response.status_code == 200
    assert get.call_args.kwargs["timeout"] == (3, 3)


@pytest.fixture
def local_cache(settings):
    """An empty in-memory default cache, where the devfolio rank keeps its last good answer."""
    settings.CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "gta-rank"},
    }
    from django.core.cache import cache

    cache.clear()
    return cache


def test_the_devfolio_rank_reads_with_no_more_than_the_time_left(inside, local_cache):
    inside(3)
    with mock.patch.object(common_views.requests, "get", return_value=answer({"college": 1})) as get:
        common_views.GTASANDSHOREAPI.as_view()(RequestFactory().get("/x/"))

    assert get.call_args.kwargs["timeout"] == (3, 3)


def test_the_devfolio_rank_keeps_its_last_answer_in_the_cache_not_a_file(local_cache, tmp_path, monkeypatch):
    """The image's app user can't write its working directory (issue 0035), so no file is kept."""
    monkeypatch.chdir(tmp_path)
    view = common_views.GTASANDSHOREAPI.as_view()
    with mock.patch.object(common_views.requests, "get", return_value=answer({"Some College": 2})):
        live = view(RequestFactory().get("/x/"))
    error = common_views.requests.exceptions.ConnectionError("down")
    with mock.patch.object(common_views.requests, "get", side_effect=error):
        fallback = view(RequestFactory().get("/x/"))

    assert live.status_code == 200
    assert live.data["response"] == {"somecollege": 2}
    assert fallback.status_code == 200
    assert fallback.data["response"] == {"somecollege": 2}
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "body",
    [["Some College", 2], {"Some College": "many"}, {"Some College": None}, {"Some College": float("inf")}],
    ids=["a list", "a word for a count", "no count", "an endless count"],
)
def test_a_devfolio_rank_it_cant_read_falls_back_and_isnt_kept(local_cache, body):
    view = common_views.GTASANDSHOREAPI.as_view()
    with mock.patch.object(common_views.requests, "get", return_value=answer({"Good College": 3})):
        view(RequestFactory().get("/x/"))
    with mock.patch.object(common_views.requests, "get", return_value=answer(body)):
        odd = view(RequestFactory().get("/x/"))

    assert odd.status_code == 200
    assert odd.data["response"] == {"goodcollege": 3}
    assert local_cache.get(common_views.GTA_SANDSHORE_FALLBACK_KEY) == {"goodcollege": 3}


def test_a_devfolio_rank_it_cant_read_with_nothing_kept_answers_503(local_cache):
    with mock.patch.object(common_views.requests, "get", return_value=answer(["Some College", 2])):
        response = common_views.GTASANDSHOREAPI.as_view()(RequestFactory().get("/x/"))

    assert response.status_code == 503
    assert local_cache.get(common_views.GTA_SANDSHORE_FALLBACK_KEY) is None


def test_the_devfolio_rank_sums_names_that_differ_only_in_spaces_and_case(local_cache):
    with mock.patch.object(common_views.requests, "get", return_value=answer({"Some College": 2, "some college": "3"})):
        response = common_views.GTASANDSHOREAPI.as_view()(RequestFactory().get("/x/"))

    assert response.data["response"] == {"somecollege": 5}


def test_the_devfolio_rank_answers_503_when_it_is_down_and_has_nothing_kept(local_cache):
    with mock.patch.object(common_views.requests, "get", return_value=answer({}, status=502)):
        response = common_views.GTASANDSHOREAPI.as_view()(RequestFactory().get("/x/"))

    assert response.status_code == 503
    assert response.data["code"] == "dependency_unavailable"


def test_a_qseverse_read_that_runs_out_of_time_stops_the_request(inside, clock):
    inside(3)
    error = qseverse_views.requests.exceptions.ReadTimeout("slow")
    with mock.patch.object(qseverse_views.requests, "get", side_effect=runs_out_then(clock, error)):
        with pytest.raises(RequestStopped):
            qseverse_views.GetAllConnectedUsersView.as_view()(RequestFactory().get("/x/"))


def test_a_qseverse_read_that_fails_with_time_left_keeps_its_own_answer(inside):
    inside(3)
    error = qseverse_views.requests.exceptions.ConnectionError("refused")
    with mock.patch.object(qseverse_views.requests, "get", side_effect=error):
        response = qseverse_views.GetAllConnectedUsersView.as_view()(RequestFactory().get("/x/"))

    assert response.data["response"] == {"error": "refused"}


@pytest.fixture
def public_profile(monkeypatch):
    """ShareUserProfileAPI.get with a public profile, and no database."""
    user = mock.Mock()
    monkeypatch.setattr(profile_view, "User", mock.Mock(**{"objects.filter.return_value.first.return_value": user}))
    monkeypatch.setattr(
        profile_view,
        "UserSettings",
        mock.Mock(**{"objects.filter.return_value.first.return_value": mock.Mock(is_public=True)}),
    )
    monkeypatch.setattr(profile_view.JWTUtils, "fetch_user_id", staticmethod(lambda request: "u1"))
    return lambda: profile_view.ShareUserProfileAPI().get(RequestFactory().get("/x/"), uuid="u1")


def test_the_profile_qr_logo_fetch_that_runs_out_of_time_stops_the_request(inside, clock, public_profile):
    inside(3)
    sent = []

    def get(url, **kwargs):
        sent.append(kwargs["timeout"])
        return runs_out_then(clock, profile_view.requests.exceptions.ReadTimeout("slow"))(url, **kwargs)

    with mock.patch.object(profile_view.requests, "get", side_effect=get), pytest.raises(RequestStopped):
        public_profile()

    assert sent == [(3, 3)]


def test_the_profile_qr_logo_fetch_that_fails_with_time_left_keeps_its_own_answer(inside, public_profile):
    inside(30)
    error = profile_view.requests.exceptions.ConnectionError("refused")
    with mock.patch.object(profile_view.requests, "get", side_effect=error) as get:
        response = public_profile()

    assert get.call_args.kwargs["timeout"] == (3, 10)
    assert response.data["message"]["general"] == ["Failed to download the logo from the URL"]
