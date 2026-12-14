"""/healthz/live, /healthz/ready and /healthz/deps: plain Django views, outside /api/v1/ (issue 0032, ADR-040).

ready is process-local: only draining fails it, never a shared dependency, so one bad MySQL or
Redis can't take every node out of the load balancer at once. Requests that need a failed
dependency fail on their own. /healthz/deps reports the shared dependencies to operators, and
only to a caller with the token (building_blocks/health/tokens.py).

Successful checks write no log lines under manage.py runserver: Daphne's runserver logs 2xx
at INFO to django.channels.server, below the django logger's ERROR level, and django.request
logs only 4xx and 5xx. Production's daphne CLI still prints every request to its access log
on stdout, which no logging setting can filter by path (issue 0033 replaces it).
"""

import logging

from django.db import connections
from django.http import Http404, JsonResponse
from django.views.decorators.http import require_safe
from django_redis import get_redis_connection

from building_blocks.health import drain, tokens

logger = logging.getLogger(__name__)

# Seconds: an operator's check answers in a few seconds even when MySQL doesn't.
MYSQL_TIMEOUT = 2


@require_safe
def live(request):
    """200 while the process is up, even while draining."""
    return JsonResponse({"status": "ok"})


@require_safe
def ready(request):
    """200 while this process can take traffic; 503 only while it drains."""
    if drain.is_draining():
        return JsonResponse({"status": "draining"}, status=503)
    return JsonResponse({"status": "ready"})


def _mysql() -> None:
    """SELECT 1 on a connection of its own, so the request's connection and its state stay untouched."""
    import MySQLdb

    # Django's parameters for the default database (PORT as an int, OPTIONS applied), with short timeouts.
    params = connections["default"].get_connection_params()
    params.update(connect_timeout=MYSQL_TIMEOUT, read_timeout=MYSQL_TIMEOUT)
    database = MySQLdb.connect(**params)
    try:
        database.cursor().execute("SELECT 1")
    finally:
        database.close()


def _redis(alias: str) -> None:
    # The alias's own socket timeouts apply (building_blocks/cache.py).
    get_redis_connection(alias).ping()


PROBES = {
    "mysql": _mysql,
    "redis_state": lambda: _redis("state"),
    "redis_cache": lambda: _redis("default"),
}


def _status(name: str, probe) -> str:
    try:
        probe()
    except Exception as error:
        # The type only: a driver's message can carry a host name or a user.
        logger.warning("/healthz/deps: %s is down (%s)", name, type(error).__name__)
        return "down"
    return "ok"


@require_safe
def deps(request):
    """Each shared dependency's status: 200 when all answer, 503 when any is down.

    404 while HEALTH_DEPS_TOKEN is unset, 403 without the right X-Health-Token header.
    """
    allowed = tokens.deps_token_ok(request)
    if allowed is None:
        raise Http404
    if not allowed:
        return JsonResponse({"status": "forbidden"}, status=403)
    found = {name: _status(name, probe) for name, probe in PROBES.items()}
    return JsonResponse(found, status=200 if all(value == "ok" for value in found.values()) else 503)
