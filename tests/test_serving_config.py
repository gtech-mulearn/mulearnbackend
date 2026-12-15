"""gunicorn, nginx and the request deadline agree with each other and with ADR-006 (issue 0033).

The timeouts must nest so that no layer gives up on a request while a layer behind it is still
running it: app deadline < nginx proxy_read_timeout < load balancer idle timeout <= gunicorn
timeout, and nginx keeps client connections open longer than the load balancer does. The admin
paths nginx gives 30 s must be the paths the app gives 29 s.

scripts/check_nginx.sh runs the nginx config for real; scripts/check_gunicorn.sh starts gunicorn.
"""

import re
import runpy
from pathlib import Path

import pytest
from django.urls import URLPattern, URLResolver, get_resolver

from building_blocks import request_deadline

ROOT = Path(__file__).resolve().parent.parent
GUNICORN_CONF = ROOT / "gunicorn.conf.py"
NGINX_CONF = ROOT / "deploy/nginx/mulearn.conf"
# ADR-006: one idle timeout for the whole balancer. It's set on AWS, not in this repository.
LOAD_BALANCER_IDLE_SECONDS = 35


def gunicorn(monkeypatch, workers=None):
    if workers is None:
        monkeypatch.delenv("WEB_WORKERS", raising=False)
    else:
        monkeypatch.setenv("WEB_WORKERS", workers)
    return runpy.run_path(str(GUNICORN_CONF))


def nginx() -> str:
    return NGINX_CONF.read_text(encoding="utf-8")


def seconds(value: str) -> int:
    match = re.fullmatch(r"(\d+)s", value)
    assert match, f"{value!r} isn't a number of seconds like 10s"
    return int(match.group(1))


def location(name: str) -> str:
    """The body of one location block."""
    match = re.search(rf"^    location {re.escape(name)} \{{\n(.*?)^    \}}", nginx(), re.MULTILINE | re.DOTALL)
    assert match, f"no location {name} in {NGINX_CONF.name}"
    return match.group(1)


def directive(text: str, name: str) -> str:
    values = re.findall(rf"^\s*{name} ([^;]+);", text, re.MULTILINE)
    assert len(values) == 1, f"expected one {name}, found {values}"
    return values[0]


def server_block() -> str:
    match = re.search(r"^server \{\n(.*?)^\}", nginx(), re.MULTILINE | re.DOTALL)
    assert match, f"no server block in {NGINX_CONF.name}"
    # Without its location blocks, so a directive found here is the server's own.
    return re.sub(r"^    location .*?^    \}\n", "", match.group(1), flags=re.MULTILINE | re.DOTALL)


def nginx_admin_paths() -> list[str]:
    match = re.search(r"^map \$uri \$mulearn_admin_path \{\n(.*?)^\}", nginx(), re.MULTILINE | re.DOTALL)
    assert match, "no admin path map"
    return re.findall(r'^\s*"~(.+)" 1;$', match.group(1), re.MULTILINE)


# gunicorn


def test_gunicorn_runs_threaded_workers_as_adr_006_says(monkeypatch):
    conf = gunicorn(monkeypatch)

    assert conf["worker_class"] == "gthread"
    assert conf["threads"] == 4
    assert conf["workers"] == 2
    assert conf["bind"] == "0.0.0.0:8000"
    assert (conf["timeout"], conf["graceful_timeout"]) == (35, 25)
    assert (conf["max_requests"], conf["max_requests_jitter"]) == (2000, 200)
    assert (conf["accesslog"], conf["errorlog"]) == ("-", "-")
    assert "%({x-request-id}i)s" in conf["access_log_format"]
    assert conf["preload_app"] is False
    assert conf["control_socket_disable"] is True


def test_web_workers_sets_the_workers(monkeypatch):
    assert gunicorn(monkeypatch, workers="5")["workers"] == 5


@pytest.mark.parametrize("value", ["0", "-1", "two", ""])
def test_a_bad_web_workers_stops_gunicorn_starting(monkeypatch, value):
    with pytest.raises(ValueError, match="WEB_WORKERS"):
        gunicorn(monkeypatch, workers=value)


# nginx


def test_nginx_limits_bodies_and_keeps_connections_past_the_balancer():
    server = server_block()

    assert directive(server, "client_max_body_size") == "10m"
    assert seconds(directive(server, "keepalive_timeout")) > LOAD_BALANCER_IDLE_SECONDS
    assert "proxy_set_header X-Request-Id $mulearn_request_id" in server
    assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for" in server


def test_nginx_sends_admin_paths_to_the_longer_timeout():
    api = location("/api/")

    assert "error_page 418 = @admin;" in api
    assert re.search(r"if \(\$mulearn_admin_path\) \{\s*return 418;\s*\}", api)


def test_every_timeout_nests_inside_the_next():
    app = seconds(directive(location("/api/"), "proxy_read_timeout"))
    admin = seconds(directive(location("@admin"), "proxy_read_timeout"))
    other = seconds(directive(location("/"), "proxy_read_timeout"))
    gunicorn_timeout = runpy.run_path(str(GUNICORN_CONF))["timeout"]

    assert (app, admin, other) == (10, 30, 10)
    assert request_deadline.DEADLINE_SECONDS < app
    assert request_deadline.ADMIN_DEADLINE_SECONDS < admin
    assert admin < LOAD_BALANCER_IDLE_SECONDS <= gunicorn_timeout


def test_nginx_and_the_app_list_the_same_admin_paths():
    assert nginx_admin_paths() == list(request_deadline.ADMIN_PATHS), (
        "deploy/nginx/mulearn.conf's map and ADMIN_PATHS in building_blocks/request_deadline.py differ"
    )


# The admin paths name real routes.


def routes(patterns=None, prefix="/") -> list[str]:
    """Every route in the URLconf as a path, with each <converter:name> as a sample segment."""
    found = []
    for entry in get_resolver().url_patterns if patterns is None else patterns:
        route = str(entry.pattern)
        if route.startswith("^"):
            continue  # a regular-expression route: none of them is an admin path
        path = prefix + re.sub(r"<[^>]+>", "x", route)
        if isinstance(entry, URLResolver):
            found += routes(entry.url_patterns, path)
        elif isinstance(entry, URLPattern):
            found.append(path)
    return found


@pytest.mark.parametrize("pattern", request_deadline.ADMIN_PATHS)
def test_each_admin_path_matches_a_route(pattern):
    matches = [path for path in routes() if re.match(pattern, path)]

    assert matches, f"{pattern} matches no route: remove it or fix it"


# Dashboard routes named for a long job: an export, an import, a CSV download or a bulk write.
LONG_JOB_ROUTE = re.compile(r"/(csv|export|import|bulk[^/]*)/")


def test_every_dashboard_export_import_csv_or_bulk_route_has_the_admin_deadline():
    short = sorted(
        path
        for path in set(routes())
        if path.startswith("/api/v1/dashboard/")
        and LONG_JOB_ROUTE.search(path)
        and request_deadline.deadline_for(path) != request_deadline.ADMIN_DEADLINE_SECONDS
    )

    assert not short, (
        "These routes look like long jobs but get the 9 s deadline. Add them to ADMIN_PATHS and to "
        "deploy/nginx/mulearn.conf's map, or make them fast:\n" + "\n".join(short)
    )
