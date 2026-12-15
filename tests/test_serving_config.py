"""gunicorn, nginx and the request deadline agree with each other and with ADR-006 (issue 0033).

The timeouts must nest so that each layer gives up after the one behind it: app deadline < nginx
proxy_read_timeout < load balancer idle timeout, and nginx keeps client connections open longer than
the load balancer does. A request the app can't stop safely still outlives nginx
(building_blocks/request_deadline.py); gunicorn's graceful stop waits longer than nginx does, so a
deploy never cuts one nginx still waits for. The admin paths nginx gives 30 s must be the paths the
app gives 29 s. nginx's own errors must be the app's JSON envelope, readable cross-origin.

scripts/check_nginx.sh runs the nginx config for real; scripts/check_gunicorn.sh starts gunicorn.
"""

import json
import re
import runpy
from pathlib import Path

import pytest
from django.conf import settings
from django.urls import URLPattern, URLResolver, get_resolver, resolve

from api.muComics.chapter.chapter_views import ChapterUploadURLAPI
from api.muComics.uploads import PDF_MAX_BYTES
from building_blocks import request_deadline
from building_blocks.api.exceptions import _body
from building_blocks.errors import RESERVED_CODES
from building_blocks.observability.middleware import INCOMING_FORMAT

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
    assert (conf["timeout"], conf["graceful_timeout"]) == (35, 35)
    assert conf["secure_scheme_headers"] == {"X-FORWARDED-PROTO": "https"}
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
    uploads = seconds(directive(location("= /api/v1/muComics/chapters/upload-url/"), "proxy_read_timeout"))
    health = seconds(directive(location("/healthz/"), "proxy_read_timeout"))

    # Every location that isn't an admin path waits as long as /api/, so the app's 9 s deadline,
    # which applies to every path but the admin ones, always ends first.
    assert (app, admin, other, uploads, health) == (10, 30, 10, 10, 10)
    assert request_deadline.DEADLINE_SECONDS < app
    assert request_deadline.ADMIN_DEADLINE_SECONDS < admin
    assert admin < LOAD_BALANCER_IDLE_SECONDS


def test_a_graceful_stop_never_cuts_a_request_nginx_still_waits_for():
    """A write runs to its end; a deploy's SIGTERM must give it at least as long as nginx does."""
    admin = seconds(directive(location("@admin"), "proxy_read_timeout"))

    assert runpy.run_path(str(GUNICORN_CONF))["graceful_timeout"] > admin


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


# Routes named for a long job: an export, an import, a CSV download or a bulk write.
LONG_JOB_ROUTE = re.compile(r"/(csv|export|import|bulk[^/]*)/")
# Routes named like a long job that keep 9 s on purpose, with the reason.
SHORT_ON_PURPOSE = {
    # Anyone can call it, so 30 s would be a cheap way to tie up threads; it is one grouped query.
    "/api/v1/public/college-wise-lc-report/csv/",
    # Launchpad is deprecated: no current client calls it.
    "/api/v1/launchpad/bulk-user-college-link/",
}


def test_every_export_import_csv_or_bulk_route_has_the_admin_deadline():
    short = sorted(
        path
        for path in set(routes())
        if LONG_JOB_ROUTE.search(path)
        and path not in SHORT_ON_PURPOSE
        and request_deadline.deadline_for(path) != request_deadline.ADMIN_DEADLINE_SECONDS
    )

    assert not short, (
        "These routes look like long jobs but get the 9 s deadline. Add them to ADMIN_PATHS and to "
        "deploy/nginx/mulearn.conf's map, or make them fast:\n" + "\n".join(short)
    )


def test_nginx_passes_on_only_the_scheme_header_gunicorn_trusts():
    server = server_block()

    assert "proxy_set_header X-Forwarded-Proto $mulearn_forwarded_proto;" in server
    assert 'proxy_set_header X-Forwarded-Ssl "";' in server
    assert 'proxy_set_header X-Forwarded-Protocol "";' in server


def test_nginx_keeps_only_the_request_ids_the_app_keeps():
    """So nginx's log and the app's agree, and the id is safe inside an error page's JSON."""
    match = re.search(r"^map \$http_x_request_id \$mulearn_request_id \{\n(.*?)^\}", nginx(), re.MULTILINE | re.DOTALL)
    assert match, "no request id map"

    assert re.findall(r'^\s*"~(.+)" \$http_x_request_id;$', match.group(1), re.MULTILINE) == [INCOMING_FORMAT.pattern]
    assert re.search(r"^\s*default \$request_id;$", match.group(1), re.MULTILINE)


def test_the_mucomics_upload_gets_room_for_its_20_mb_pdfs():
    path = "/api/v1/muComics/chapters/upload-url/"
    limit = directive(location(f"= {path}"), "client_max_body_size")
    megabytes = re.fullmatch(r"(\d+)m", limit)
    assert megabytes, limit

    assert resolve(path).func.view_class is ChapterUploadURLAPI
    assert PDF_MAX_BYTES < int(megabytes.group(1)) * 1024 * 1024 <= PDF_MAX_BYTES + 1024 * 1024


# nginx's own errors.

NGINX_ERRORS = {502: "bad_gateway", 504: "gateway_timeout", 413: "payload_too_large"}


def error_pages(block: str) -> dict[int, str]:
    return {int(code): name for code, name in re.findall(r"^\s*error_page (\d+) = (@\w+);", block, re.MULTILINE)}


def test_nginx_answers_its_own_errors_from_its_json_pages():
    expected = {code: f"@mulearn_{code}" for code in NGINX_ERRORS}

    assert {code: name for code, name in error_pages(server_block()).items() if code in NGINX_ERRORS} == expected
    assert not re.search(r"^\s*proxy_intercept_errors ", nginx(), re.MULTILINE), (
        "the app's own errors must pass through"
    )


def test_a_location_with_an_error_page_of_its_own_repeats_the_json_ones():
    """An error_page in a location hides every server-level one."""
    blocks = re.findall(r"^    location (\S+(?: \S+)?) \{\n(.*?)^    \}", nginx(), re.MULTILINE | re.DOTALL)
    with_own = [name for name, body in blocks if "error_page" in body]

    assert with_own == ["/api/"]
    api = location("/api/")
    assert {code: name for code, name in error_pages(api).items() if code in NGINX_ERRORS} == {
        code: f"@mulearn_{code}" for code in NGINX_ERRORS
    }
    # @admin is reached through error_page 418, and still needs the JSON pages for its own errors.
    assert directive(api, "recursive_error_pages") == "on"


@pytest.mark.parametrize(("status", "code"), NGINX_ERRORS.items())
def test_each_nginx_error_page_is_the_apps_envelope_readable_cross_origin(status, code):
    page = location(f"@mulearn_{status}")
    returned = re.fullmatch(rf"{status} '(.+)'", directive(page, "return"))
    assert returned, directive(page, "return")
    rendered = json.loads(returned.group(1).replace("${mulearn_request_id}", "check-0033-id"))
    envelope = _body(http_status=status, code=code, general=["x"])

    assert rendered.keys() == envelope.keys()
    assert rendered["message"].keys() == envelope["message"].keys()
    assert (rendered["hasError"], rendered["statusCode"], rendered["code"]) == (True, status, code)
    assert rendered["message"]["fields"] == {} and rendered["response"] == {}
    assert len(rendered["message"]["general"]) == 1
    assert rendered["requestId"] == "check-0033-id"
    assert code in RESERVED_CODES

    assert directive(page, "default_type") == "application/json"
    headers = dict(re.findall(r'^\s*add_header (\S+) "?([^";]+)"? always;$', page, re.MULTILINE))
    assert settings.CORS_ALLOW_ALL_ORIGINS and not getattr(settings, "CORS_ALLOW_CREDENTIALS", False)
    assert headers == {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers": ", ".join(settings.CORS_EXPOSE_HEADERS),
        "X-Request-Id": "$mulearn_request_id",
        "Cache-Control": "no-store",
    }


def test_nginx_tells_the_app_when_it_passed_the_request_on():
    """The app's deadline counts from then, including the wait for a gunicorn thread."""
    assert 'proxy_set_header X-Request-Start "t=${msec}"' in server_block()


def test_the_deadline_middleware_is_last_so_every_other_middleware_handles_its_503():
    from django.conf import settings

    assert settings.MIDDLEWARE[-1] == "building_blocks.request_deadline.RequestDeadlineMiddleware"


@pytest.mark.parametrize("path", sorted(SHORT_ON_PURPOSE))
def test_each_route_kept_short_on_purpose_exists_and_is_short(path):
    assert path in routes()
    assert request_deadline.deadline_for(path) == request_deadline.DEADLINE_SECONDS
