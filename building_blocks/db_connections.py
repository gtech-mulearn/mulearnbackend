"""Persistent database connections, and why ASGI never keeps one (issue 0046, ADR-019).

CONN_MAX_AGE (typed configuration, default 0) is how many seconds, counted from when it was opened,
a thread's database connection may be reused; Django checks it at the start and end of each request,
so an idle thread keeps its connection until its next request. 0 closes it at the end of every request.
Under gunicorn gthread a worker's threads live as long as the worker, so a kept connection is reused
by that thread's next request. CONN_HEALTH_CHECKS pings a kept connection before a request first
uses it and reconnects when MySQL has dropped it; a connection opened in the same request isn't
pinged.

Under ASGI (daphne, and manage.py runserver with daphne installed) Django runs every request on a
thread of its own (asgiref's ThreadSensitiveContext), and connections belong to a thread. A kept
connection then belongs to a thread that is about to end: nothing reuses or closes it until
garbage collection does, and with unbounded concurrency the server runs out of connections.

mulearnbackend/asgi.py calls refuse_persistent_connections_under_asgi(). It refuses to start when
any database keeps connections. From then on every connection the process opens closes at the end
of its request, as with 0, so a value changed after start-up can't bring the leak back; that change
is logged as an error once per database.
"""

import logging
import time

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db.backends.signals import connection_created

logger = logging.getLogger(__name__)

# Set by refuse_persistent_connections_under_asgi(); read on every new connection.
_under_asgi = False
_reported: set[str] = set()


def _kept(databases) -> dict[str, object]:
    """The databases whose connections outlive a request, with their CONN_MAX_AGE (None keeps them forever)."""
    kept = {}
    for alias, database in databases.items():
        max_age = database.get("CONN_MAX_AGE", 0)
        if max_age != 0:
            kept[alias] = max_age
    return kept


def refuse_persistent_connections_under_asgi(databases=None) -> None:
    """Refuse to serve ASGI with persistent connections, now and for the life of the process.

    databases defaults to settings.DATABASES.
    """
    global _under_asgi
    kept = _kept(settings.DATABASES if databases is None else databases)
    if kept:
        shown = ", ".join(f"{alias} has CONN_MAX_AGE={max_age!r}" for alias, max_age in sorted(kept.items()))
        raise ImproperlyConfigured(
            f"Persistent database connections leak under ASGI ({shown}). Set CONN_MAX_AGE=0, or "
            "serve with gunicorn (gunicorn -c gunicorn.conf.py mulearnbackend.wsgi); see deploy/README.md."
        )
    _under_asgi = True
    connection_created.connect(_close_at_end_of_request, dispatch_uid=__name__)


def _close_at_end_of_request(sender, connection, **kwargs) -> None:
    """Under ASGI, close every new connection when its request ends, whatever CONN_MAX_AGE says now."""
    if not _under_asgi:
        return
    max_age = connection.settings_dict.get("CONN_MAX_AGE", 0)
    if max_age != 0 and connection.alias not in _reported:
        _reported.add(connection.alias)
        logger.error(
            "CONN_MAX_AGE of database %s was changed to %r after an ASGI server started; "
            "its connections still close at the end of each request",
            connection.alias,
            max_age,
        )
    # What CONN_MAX_AGE=0 sets: close_old_connections() closes it when the request ends.
    connection.close_at = time.monotonic()
