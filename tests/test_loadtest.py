"""The load-test scenarios (issue 0038): where they may run, what they send, and what passes.

k6 isn't run here. tests/loadtest/harness.mjs runs each scenario under node with k6's modules
stubbed, so these tests hold what the scenarios do on their own: they refuse production and the
shared development server, sign the seeded users in, read the learner routes with their sessions
and renew them, and slow and heal the auth server through toxiproxy. They are skipped where node
isn't installed. A real run is the maintainer's, on staging (loadtest/README.md).
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from django.urls import resolve

ROOT = Path(__file__).resolve().parent.parent
HARNESS = ROOT / "tests" / "loadtest" / "harness.mjs"
NODE = shutil.which("node")
# CI's runners have node, so there a missing node fails the run instead of skipping these.
pytestmark = pytest.mark.skipif(NODE is None and not os.environ.get("CI"), reason="node isn't installed")

LOCAL = "http://localhost:8000"
TOXIPROXY = "http://localhost:8474"
USERS = [
    {"emailOrMuid": "loadtest-1@loadtest.invalid", "password": "first-secret"},
    {"emailOrMuid": "loadtest-2@loadtest.invalid", "password": "second-secret"},
]
USERS_FILE = {"users.json": json.dumps(USERS)}


def run(case: dict) -> dict:
    assert NODE, "these tests need node (CI's runners have it)"
    done = subprocess.run(
        [NODE, str(HARNESS)],
        input=json.dumps(case),
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def probe(script: str, fn: str, *args, env: dict | None = None) -> dict:
    case = {"script": script, "env": env or {}, "files": USERS_FILE, "probe": [{"fn": fn, "args": list(args)}]}
    result = run(case)
    assert result["error"] is None, result["error"]
    return result["probes"][0]


def signed_in(n: int = 2) -> list[dict]:
    """A sign-in answer for each user, in order."""
    return [
        {
            "method": "POST",
            "url": "/api/v1/auth/user-authentication/$",
            "status": 200,
            "body": {"hasError": False, "response": {"accessToken": f"A{i}", "refreshToken": f"R{i}"}},
            "times": 1,
        }
        for i in range(1, n + 1)
    ]


# ── where a run may go (lib/target.js) ──────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        "https://mulearn.org",
        "https://app.mulearn.org",
        "https://dev.mulearn.org",
        "https://be.mulearn.org",
        "https://api.mulearn.org:443/",
        "HTTPS://MuLearn.ORG",
        "https://mulearn.org.",
        "https://notstaging.mulearn.org",
        "https://localhost.mulearn.org",
        # "staging" in a label of another zone: dev's, or production's API.
        "https://staging.dev.mulearn.org",
        "https://staging.api.mulearn.org",
        # More than one trailing dot.
        "https://api.mulearn.org..",
    ],
)
def test_production_and_the_shared_dev_server_are_refused(url):
    result = probe("lib/target.js", "checkTarget", url, "", "BASE_URL")
    assert "never production or the shared development server" in result["error"]


@pytest.mark.parametrize("url", ["https://mulearn.org", "https://dev.mulearn.org", "https://api.mulearn.org.."])
def test_allow_host_never_allows_production(url):
    host = url.split("//")[1]
    result = probe("lib/target.js", "checkTarget", url, f"{host},{host}.", "BASE_URL")
    assert "never production" in result["error"]


@pytest.mark.parametrize(
    "host",
    [
        "8.8.8.8",  # a public address, as production's is
        "172.32.0.1",
        "100.128.0.1",
        "010.0.0.1",  # octal to some resolvers: 8.0.0.1
        "10.1",
        "167772161",
        "0xa000001",
        "[2001:db8::1]",
        "[fc::1]",  # 00fc::1, not unique-local
        "api.example.com",
    ],
)
def test_allow_host_takes_only_private_hosts(host):
    url = f"http://{host}:8000"
    result = probe("lib/target.js", "checkTarget", url, host, "BASE_URL")
    assert "ALLOW_HOST takes only private addresses" in result["error"]


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost@mulearn.org",  # user info: the host would be mulearn.org
        "https://staging.mulearn.org/api",  # a path
        "https://staging.mulearn.org?x=1",
        "ftp://localhost",
        "localhost:8000",
        "",
        "http://local host",
        "http://%6dulearn.org",
    ],
)
def test_anything_but_an_origin_is_refused(url):
    assert "must be an http(s) origin" in probe("lib/target.js", "checkTarget", url, "", "BASE_URL")["error"]


@pytest.mark.parametrize(
    "url",
    [
        "http://10.0.0.5:8000",
        "https://staging.mulearn.org.example.com",
        "http://127.0.0.1.nip.io",
        "http://127.000.000.001:8000",
        "http://127.1.2.999",
    ],
)
def test_another_host_needs_allow_host(url):
    assert "-e ALLOW_HOST=" in probe("lib/target.js", "checkTarget", url, "", "BASE_URL")["error"]


@pytest.mark.parametrize(
    ("url", "allow"),
    [
        ("http://other-db.internal:8000", "db.internal"),
        ("http://box.local", "ox.local"),
        ("http://a.toxiproxy.internal", "toxiproxy.internal"),
        ("http://10.0.0.5:8000", "10.0.0.50"),
    ],
)
def test_allow_host_names_whole_hosts(url, allow):
    assert "-e ALLOW_HOST=" in probe("lib/target.js", "checkTarget", url, allow, "BASE_URL")["error"]


@pytest.mark.parametrize(
    ("url", "allow", "origin"),
    [
        ("http://localhost:8000", "", "http://localhost:8000"),
        ("http://127.0.0.1:8000/", "", "http://127.0.0.1:8000"),
        ("http://127.255.10.0", "", "http://127.255.10.0"),
        ("http://[::1]:8000", "", "http://[::1]:8000"),
        ("http://host.docker.internal:8000", "", "http://host.docker.internal:8000"),
        ("https://staging.mulearn.org", "", "https://staging.mulearn.org"),
        ("https://be-staging.mulearn.org", "", "https://be-staging.mulearn.org"),
        ("https://api.staging.mulearn.org", "", "https://api.staging.mulearn.org"),
        ("http://10.0.0.5:8000", "10.0.0.5", "http://10.0.0.5:8000"),
        ("http://172.16.0.9:8000", "10.0.0.5, 172.16.0.9", "http://172.16.0.9:8000"),
        ("http://192.168.1.4", "192.168.1.4.", "http://192.168.1.4"),
        ("http://100.64.0.1:8000", "100.64.0.1", "http://100.64.0.1:8000"),
        ("http://[fd12::1]:8000", "fd12::1", "http://[fd12::1]:8000"),
        ("http://toxiproxy:8474", "10.0.0.5,toxiproxy", "http://toxiproxy:8474"),
        ("http://auth.staging.internal:8666", "AUTH.staging.internal", "http://auth.staging.internal:8666"),
        ("http://box.local", "box.local", "http://box.local"),
    ],
)
def test_this_machine_staging_and_the_allowed_host_are_used(url, allow, origin):
    assert probe("lib/target.js", "checkTarget", url, allow, "BASE_URL") == {"value": origin}


# ── the routes and settings (lib/settings.js) ───────────────────────────────


def test_the_learner_routes_are_backend_gets_and_their_shares_add_up():
    routes = probe("lib/settings.js", "LEARNER_ROUTES")["value"]
    assert [r["name"] for r in routes] == ["profile", "leaderboard", "tasks", "interest_groups"]
    assert sum(r["share"] for r in routes) == 100
    for route in routes:
        match = resolve(route["path"])
        view = getattr(match.func, "view_class", None) or getattr(match.func, "cls", None)
        assert view is not None and hasattr(view, "get"), route


@pytest.mark.parametrize("path", ["/api/v1/auth/user-authentication/", "/api/v1/auth/refresh-token/"])
def test_the_auth_routes_the_scenarios_call_exist(path):
    view = resolve(path).func
    assert hasattr(getattr(view, "view_class", None) or getattr(view, "cls", None), "post")


@pytest.mark.parametrize(
    ("random", "name"),
    [
        (0, "profile"),
        (0.2999, "profile"),
        (0.3, "leaderboard"),
        (0.5499, "leaderboard"),
        (0.55, "tasks"),
        (0.7999, "tasks"),
        (0.8, "interest_groups"),
        (0.9999, "interest_groups"),
    ],
)
def test_routes_are_picked_by_their_shares(random, name):
    assert probe("lib/settings.js", "pickRoute", random)["value"]["name"] == name


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("", "isn't JSON"),
        ("[]", "at least one"),
        ("{}", "at least one"),
        ('[{"emailOrMuid": "a@x"}]', 'entry 0 needs "emailOrMuid" and "password"'),
        ('[{"emailOrMuid": "", "password": "p"}]', "entry 0 needs"),
        ('[{"emailOrMuid": "a", "password": "p"}, null]', "entry 1 needs"),
    ],
)
def test_a_bad_users_file_is_refused(text, error):
    assert error in probe("lib/settings.js", "parseUsers", text)["error"]


def test_a_user_keeps_only_what_the_sign_in_takes():
    text = json.dumps([{"emailOrMuid": "a", "password": "p", "note": "x"}])
    assert probe("lib/settings.js", "parseUsers", text)["value"] == [{"emailOrMuid": "a", "password": "p"}]


@pytest.mark.parametrize(("text", "seconds"), [("30m", 1800), ("90s", 90), ("1h30m", 5400), ("10m", 600)])
def test_durations(text, seconds):
    assert probe("lib/settings.js", "durationSeconds", text, "D")["value"] == seconds


@pytest.mark.parametrize("text", ["", "0s", "30", "5 m", "1d", "m"])
def test_a_bad_duration_is_refused(text):
    assert "must be" in probe("lib/settings.js", "durationSeconds", text, "D")["error"]


@pytest.mark.parametrize(("raw", "value"), [("", 20), ("5", 5), ("0.5", 0.5)])
def test_positive_numbers(raw, value):
    assert probe("lib/settings.js", "positiveNumber", raw, 20, "RATE")["value"] == value


@pytest.mark.parametrize("raw", ["0", "-1", "abc", "Infinity"])
def test_a_bad_number_is_refused(raw):
    assert "positive number" in probe("lib/settings.js", "positiveNumber", raw, 20, "RATE")["error"]


def test_a_rate_or_a_count_of_virtual_users_is_whole():
    assert probe("lib/settings.js", "positiveInteger", "40", 20, "RATE")["value"] == 40
    assert probe("lib/settings.js", "positiveInteger", "", 20, "RATE")["value"] == 20
    assert "whole number" in probe("lib/settings.js", "positiveInteger", "0.5", 20, "RATE")["error"]
    assert "positive number" in probe("lib/settings.js", "positiveInteger", "-2", 20, "RATE")["error"]


@pytest.mark.parametrize("name", ["RATE", "MAX_VUS"])
def test_steady_state_refuses_a_fraction_of_a_virtual_user(name):
    result = steady({name: "2.5"}, steps=[{"call": "setup"}])
    assert f"{name} must be a whole number" in result["error"]
    assert result["requests"] == []


@pytest.mark.parametrize("name", ["RATE", "AUTH_RATE"])
def test_slow_dependency_refuses_a_fraction_of_a_rate(name):
    result = slow({name: "0.5"}, steps=[{"call": "setup"}])
    assert f"{name} must be a whole number" in result["error"]
    assert result["requests"] == []


# ── steady_state.js ─────────────────────────────────────────────────────────


def steady(env: dict | None = None, **case) -> dict:
    return run(
        {
            "script": "steady_state.js",
            "env": {"BASE_URL": LOCAL, "USERS_FILE": "users.json", **(env or {})},
            "files": USERS_FILE,
            **case,
        }
    )


@pytest.mark.parametrize("base", ["https://mulearn.org", "https://app.mulearn.org", "https://dev.mulearn.org"])
def test_steady_state_refuses_production_before_sending_anything(base):
    result = steady({"BASE_URL": base}, steps=[{"call": "setup"}, {"call": "default"}])
    assert "never production" in result["error"]
    assert result["requests"] == []


def test_steady_state_runs_the_issue_s_load_when_nothing_is_set():
    learners = steady()["options"]["scenarios"]["learners"]
    assert (learners["rate"], learners["duration"], learners["maxVUs"]) == (20, "30m", 200)


@pytest.mark.parametrize(("name", "files", "read"), [("", {}, "users.json"), ("other.json", USERS_FILE, "other.json")])
def test_steady_state_needs_the_users_file(name, files, read):
    result = run(
        {
            "script": "steady_state.js",
            "env": {"BASE_URL": LOCAL, "USERS_FILE": name},
            "files": files,
            "steps": [{"call": "setup"}],
        }
    )
    assert result["error"].startswith(f"Can't read the users file {read}. Put the seeded load-test users in")
    assert result["requests"] == []


def test_the_users_file_is_users_json_by_default():
    result = run(
        {
            "script": "steady_state.js",
            "env": {"BASE_URL": LOCAL},
            "files": USERS_FILE,
            "responses": signed_in(),
            "steps": [{"call": "setup"}],
        }
    )
    assert result["error"] is None
    assert [json.loads(r["body"]) for r in result["requests"]] == USERS


def test_steady_state_runs_the_issue_s_thresholds_at_the_rate_asked():
    options = steady({"RATE": "5"})["options"]
    learners = options["scenarios"]["learners"]
    assert learners["executor"] == "constant-arrival-rate"
    assert (learners["rate"], learners["timeUnit"], learners["duration"]) == (5, "1s", "30m")
    assert options["thresholds"] == {
        "http_req_duration{kind:learner}": ["p(95)<300"],
        "http_req_failed": ["rate<0.005"],
    }


def test_steady_state_signs_each_user_in_and_reads_with_their_session():
    result = steady(
        responses=[*signed_in(), {"method": "GET", "url": "/api/v1/", "status": 200, "body": {}}],
        random=[0.6],
        steps=[{"call": "setup"}, {"call": "default", "vu": 2}],
    )
    assert result["error"] is None
    sign_ins, read = result["requests"][:2], result["requests"][2]
    assert [json.loads(r["body"]) for r in sign_ins] == USERS
    assert all(r["url"] == f"{LOCAL}/api/v1/auth/user-authentication/" for r in sign_ins)
    assert read["method"] == "GET"
    assert read["url"] == f"{LOCAL}/api/v1/dashboard/task/list/"
    assert read["headers"] == {"Authorization": "Bearer A2"}  # the second user, for VU 2
    assert read["tags"] == {"kind": "learner", "name": "tasks"}
    assert result["checks"] == [{"name": "learner route answered 200", "ok": True}]


@pytest.mark.parametrize("script", ["steady_state.js", "slow_dependency.js"])
@pytest.mark.parametrize(
    ("answer", "status"),
    [
        ({"status": 401}, 401),
        # Without a refresh token the session couldn't be renewed later in the run.
        ({"status": 200, "body": {"response": {"accessToken": "A2"}}}, 200),
        ({"status": 200, "body": "not json"}, 200),
    ],
)
def test_a_user_who_cant_sign_in_stops_the_run_without_naming_them(script, answer, status):
    result = run(
        {
            "script": script,
            "env": {"BASE_URL": LOCAL, "TOXIPROXY_URL": TOXIPROXY},
            "files": USERS_FILE,
            "responses": [signed_in(1)[0], {"method": "POST", "url": "user-authentication", **answer}],
            "steps": [{"call": "setup"}],
        }
    )
    assert result["error"] == f"Test user 1 couldn't sign in (HTTP {status})."
    assert "loadtest-2" not in result["error"]
    assert len(result["requests"]) == 2  # nothing sent after it, toxiproxy included


def test_steady_state_renews_each_session_on_time_through_the_backend():
    result = steady(
        {"RENEW_SECONDS": "600"},
        responses=[
            *signed_in(),
            {
                "method": "POST",
                "url": "/api/v1/auth/refresh-token/$",
                "status": 200,
                "body": {"response": {"accessToken": "A1-renewed", "refreshToken": "R1"}},
            },
            {"method": "GET", "url": "/api/v1/", "status": 200, "body": {}},
        ],
        steps=[
            {"call": "setup"},
            {"call": "default"},
            {"call": "default", "advanceMs": 599_000},
            {"call": "default", "advanceMs": 1_000},
        ],
    )
    assert result["error"] is None
    kinds = [(r["method"], r["url"].removeprefix(LOCAL)) for r in result["requests"][2:]]
    assert [k[0] for k in kinds] == ["GET", "GET", "POST", "GET"]
    renewal = result["requests"][4]
    assert renewal["url"] == f"{LOCAL}/api/v1/auth/refresh-token/"
    assert json.loads(renewal["body"]) == {"refreshToken": "R1"}
    assert renewal["tags"] == {"kind": "auth", "name": "refresh"}
    assert result["requests"][5]["headers"] == {"Authorization": "Bearer A1-renewed"}


def test_a_virtual_user_k6_starts_late_renews_on_the_sign_in_s_clock():
    """k6 adds virtual users mid-run to keep the rate; their tokens are as old as the sign-in."""
    result = steady(
        {"RENEW_SECONDS": "600"},
        responses=[
            *signed_in(),
            {
                "method": "POST",
                "url": "/api/v1/auth/refresh-token/$",
                "status": 200,
                "body": {"response": {"accessToken": "A2-renewed", "refreshToken": "R2"}},
            },
            {"method": "GET", "url": "/api/v1/", "status": 200, "body": {}},
        ],
        steps=[
            {"call": "setup"},
            {"call": "default", "vu": 1},
            {"call": "default", "vu": 2, "advanceMs": 650_000},
            {"call": "default", "vu": 2, "advanceMs": 1_000},
        ],
    )
    assert result["error"] is None
    sent = [(r["method"], r["headers"]) for r in result["requests"][2:]]
    assert sent == [
        ("GET", {"Authorization": "Bearer A1"}),
        ("POST", {"Content-Type": "application/json"}),  # VU 2's first call: 650 s after the sign-in
        ("GET", {"Authorization": "Bearer A2-renewed"}),
        ("GET", {"Authorization": "Bearer A2-renewed"}),  # not renewed again a second later
    ]
    assert json.loads(result["requests"][3]["body"]) == {"refreshToken": "R2"}


# The backend refuses a lapsed token with 401, or with 403 and statusCode 1000 (utils/permission.py).
LAPSED = [
    {"status": 401},
    {
        "status": 403,
        "body": {"hasError": True, "message": {"general": ["Token Expired or Invalid"]}, "statusCode": 1000},
    },
]


@pytest.mark.parametrize("lapsed", LAPSED)
def test_a_lapsed_session_is_renewed_once_and_the_read_sent_again(lapsed):
    result = steady(
        responses=[
            *signed_in(),
            {"method": "GET", "url": "/api/v1/", **lapsed, "times": 1},
            {
                "method": "POST",
                "url": "refresh-token",
                "status": 200,
                "body": {"response": {"accessToken": "A1-new", "refreshToken": "R1-new"}},
            },
            {"method": "GET", "url": "/api/v1/", "status": 200, "body": {}},
        ],
        steps=[{"call": "setup"}, {"call": "default"}],
    )
    first, renewal, again = result["requests"][2:]
    assert first["headers"] == {"Authorization": "Bearer A1"}
    assert renewal["method"] == "POST"
    assert again["headers"] == {"Authorization": "Bearer A1-new"}
    assert again["url"] == first["url"]
    assert result["checks"] == [{"name": "learner route answered 200", "ok": True}]


@pytest.mark.parametrize(
    "refused",
    [
        {"status": 403, "body": {"hasError": True, "message": {"general": ["No permission"]}, "statusCode": 403}},
        {"status": 403, "body": "Forbidden"},
    ],
)
def test_a_read_refused_for_another_reason_is_not_renewed(refused):
    result = steady(
        responses=[*signed_in(), {"method": "GET", "url": "/api/v1/", **refused}],
        steps=[{"call": "setup"}, {"call": "default"}],
    )
    assert [r["method"] for r in result["requests"][2:]] == ["GET"]
    assert result["checks"] == [{"name": "learner route answered 200", "ok": False}]


@pytest.mark.parametrize("lapsed", LAPSED)
def test_a_failed_renewal_keeps_the_session_and_fails_the_check(lapsed):
    result = steady(
        responses=[
            *signed_in(),
            {"method": "GET", "url": "/api/v1/", **lapsed},
            {"method": "POST", "url": "refresh-token", "status": 503},
        ],
        steps=[{"call": "setup"}, {"call": "default"}],
    )
    assert [r["method"] for r in result["requests"][2:]] == ["GET", "POST"]  # no second read
    assert result["checks"] == [{"name": "learner route answered 200", "ok": False}]


# ── slow_dependency.js ──────────────────────────────────────────────────────


def slow(env: dict | None = None, **case) -> dict:
    return run(
        {
            "script": "slow_dependency.js",
            "env": {"BASE_URL": LOCAL, "USERS_FILE": "users.json", "TOXIPROXY_URL": TOXIPROXY, **(env or {})},
            "files": USERS_FILE,
            **case,
        }
    )


TOXIC_URL = f"{TOXIPROXY}/proxies/authserver/toxics"


@pytest.mark.parametrize(
    ("env", "error"),
    [
        ({"BASE_URL": "https://mulearn.org"}, "never production"),
        ({"TOXIPROXY_URL": "https://mulearn.org:8474"}, "Refusing mulearn.org in TOXIPROXY_URL"),
        ({"TOXIPROXY_URL": ""}, "TOXIPROXY_URL must be an http(s) origin"),
        ({"SLOW_FOR": "11m"}, "SLOW_FOR can be at most 10m"),
        ({"LATENCY_MS": "30001"}, "LATENCY_MS can be at most 30000"),
        ({"PROXY": "authserver/../x"}, "PROXY must be a toxiproxy proxy name"),
        ({"LOAD_SHARE": "0"}, "LOAD_SHARE must be a positive number"),
        ({"LOAD_SHARE": "1.5"}, "LOAD_SHARE is a share of RATE, at most 1"),
        ({"USERS_FILE": "missing.json"}, "Can't read the users file missing.json"),
    ],
)
def test_slow_dependency_refuses_bad_settings_before_sending_anything(env, error):
    result = slow(env, steps=[{"call": "setup"}])
    assert error in result["error"]
    assert result["requests"] == []


def test_slow_dependency_runs_the_issue_s_thresholds_and_timeline():
    options = slow({"RATE": "20", "SLOW_FOR": "5m"})["options"]
    scenarios = options["scenarios"]
    assert scenarios["learners"]["rate"] == 12  # 60% of 20
    # Slow for 300 s; the toxic comes off 6 s later, once a renewal sent at the end has had its 5 s;
    # then 60 s to recover and 60 s checked.
    assert scenarios["learners"]["duration"] == "426s"
    assert scenarios["auth_slow"]["duration"] == "300s"
    assert scenarios["lift"]["startTime"] == "306s"
    assert (scenarios["recovery"]["startTime"], scenarios["recovery"]["duration"]) == ("366s", "60s")
    lift = slow({"SLOW_FOR": "2m", "LATENCY_MS": "2500"})["options"]["scenarios"]["lift"]
    assert lift["startTime"] == "124s"
    assert options["thresholds"] == {
        "http_req_duration{kind:learner}": ["p(99)<1000"],
        "http_req_failed{kind:learner}": ["rate<0.005"],
        "http_req_duration{scenario:auth_slow}": ["max<2500"],
        "auth_failed_fast": ["rate>=0.99"],
        "auth_recovered": ["rate>=0.99"],
    }


def test_slow_dependency_signs_in_first_then_slows_the_auth_server():
    result = slow(
        responses=[
            *signed_in(),
            {"method": "DELETE", "url": "/toxics/loadtest-latency$", "status": 404},
            {"method": "POST", "url": "/proxies/authserver/toxics$", "status": 200, "body": {}},
        ],
        steps=[{"call": "setup"}],
    )
    assert result["error"] is None
    methods = [(r["method"], r["url"]) for r in result["requests"]]
    assert methods == [
        ("POST", f"{LOCAL}/api/v1/auth/user-authentication/"),
        ("POST", f"{LOCAL}/api/v1/auth/user-authentication/"),
        ("DELETE", f"{TOXIC_URL}/loadtest-latency"),  # a toxic left by a killed run
        ("POST", TOXIC_URL),
    ]
    assert json.loads(result["requests"][3]["body"]) == {
        "name": "loadtest-latency",
        "type": "latency",
        "stream": "downstream",
        "toxicity": 1,
        "attributes": {"latency": 5000, "jitter": 0},
    }
    assert result["requests"][2]["expected"] == [204, 404]


def test_slow_dependency_stops_when_toxiproxy_refuses_the_toxic():
    result = slow(
        responses=[
            *signed_in(),
            {"method": "DELETE", "url": "toxics", "status": 404},
            {"method": "POST", "url": "toxics$", "status": 404},
        ],
        steps=[{"call": "setup"}],
    )
    assert result["error"] == "toxiproxy refused the latency toxic on proxy authserver (HTTP 404)."


def setup_ok() -> list[dict]:
    return [
        *signed_in(),
        {"method": "DELETE", "url": "toxics", "status": 204, "times": 1},
        {"method": "POST", "url": "toxics$", "status": 200, "body": {}},
    ]


@pytest.mark.parametrize(
    ("status", "duration", "fast"),
    [(503, 1200, True), (503, 2499, True), (503, 3000, False), (200, 5100, False), (502, 100, False)],
)
def test_a_renewal_while_auth_is_slow_counts_only_as_a_503_within_2_5_s(status, duration, fast):
    result = slow(
        responses=[*setup_ok(), {"method": "POST", "url": "refresh-token", "status": status, "duration": duration}],
        steps=[{"call": "setup"}, {"call": "authWhileSlow"}],
    )
    renewal = result["requests"][-1]
    assert json.loads(renewal["body"]) == {"refreshToken": "R1"}
    assert renewal["expected"] == [{"min": 200, "max": 299}, 503]  # the 503 wanted isn't a failure
    assert result["metrics"] == [{"name": "auth_failed_fast", "value": fast}]


def test_the_auth_server_is_healed_when_the_slow_time_ends_and_at_teardown():
    result = slow(
        responses=[*setup_ok(), {"method": "DELETE", "url": "toxics/loadtest-latency$", "status": 204}],
        steps=[{"call": "setup"}, {"call": "lift"}, {"call": "teardown"}],
    )
    deletes = [r for r in result["requests"] if r["method"] == "DELETE"]
    assert [d["url"] for d in deletes] == [f"{TOXIC_URL}/loadtest-latency"] * 3
    assert result["checks"] == [{"name": "latency toxic removed", "ok": True}]


@pytest.mark.parametrize(
    ("answer", "ok"),
    [
        ({"status": 200, "body": {"response": {"accessToken": "A1-new", "refreshToken": "R1"}}}, True),
        ({"status": 200, "body": {"response": {}}}, False),
        ({"status": 503}, False),
    ],
)
def test_auth_must_work_again_after_it_recovers(answer, ok):
    result = slow(
        responses=[*setup_ok(), {"method": "POST", "url": "refresh-token", **answer}],
        steps=[{"call": "setup"}, {"call": "authAfterRecovery"}],
    )
    assert result["metrics"] == [{"name": "auth_recovered", "value": ok}]


def test_learners_read_with_their_sessions_while_auth_is_slow():
    result = slow(
        responses=[*setup_ok(), {"method": "GET", "url": "/api/v1/", "status": 200, "body": {}}],
        random=[0.35],
        steps=[{"call": "setup"}, {"call": "learner", "vu": 1}],
    )
    read = result["requests"][-1]
    assert read["url"] == f"{LOCAL}/api/v1/leaderboard/students/"
    assert read["headers"] == {"Authorization": "Bearer A1"}
    assert read["tags"] == {"kind": "learner", "name": "leaderboard"}


@pytest.mark.parametrize("status", [500, 403, 401])
def test_a_learner_read_that_fails_fast_counts_against_the_run(status):
    """Greptile on #3586: fast errors met the duration threshold, so broken routes could pass."""
    result = slow(
        responses=[*setup_ok(), {"method": "GET", "url": "/api/v1/", "status": status, "body": {}}],
        random=[0.35],
        steps=[{"call": "setup"}, {"call": "learner", "vu": 1}],
    )
    read = result["requests"][-1]
    # No responseCallback: k6's own rule (200-399) applies, so http_req_failed{kind:learner} counts
    # this read, and the run fails past 0.5% of them.
    assert read["tags"]["kind"] == "learner"
    assert read["expected"] is None
    assert result["options"]["thresholds"]["http_req_failed{kind:learner}"] == ["rate<0.005"]
    assert result["checks"] == [{"name": "learner route answered 200", "ok": False}]


# ── what never leaves the machine ───────────────────────────────────────────


def ignored(path: str) -> bool:
    return subprocess.run(["git", "check-ignore", "-q", path], cwd=ROOT, check=False).returncode == 0


@pytest.mark.parametrize("path", ["loadtest/k6/users.json", "loadtest/k6/users-staging.json", "loadtest/users.json"])
def test_the_users_file_is_never_committed(path):
    assert ignored(path)


@pytest.mark.parametrize(
    "path", ["loadtest/k6/steady_state.js", "loadtest/k6/lib/settings.js", "docs/perf/2027-01-18-steady_state.md"]
)
def test_the_scenarios_and_their_results_are_committed(path):
    assert not ignored(path)


def test_the_load_tests_are_left_out_of_the_image():
    assert "loadtest/" in (ROOT / ".dockerignore").read_text().splitlines()
