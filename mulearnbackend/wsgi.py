"""
WSGI config for mulearnbackend project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/4.1/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'mulearnbackend.settings')

# Traces, metrics and error reports, each off until configured (issue 0043). Before the application
# is made, which reads the middleware the tracing adds. gunicorn imports this module in every worker
# (preload_app is off), so each worker sets up its own exporters.
from building_blocks.observability import otel, sentry  # noqa: E402

otel.setup("web")
sentry.setup()

# Without a caller's sentry-trace and baggage headers, which Sentry would otherwise follow.
application = sentry.wsgi_without_sentry_trace(get_wsgi_application())

# Warn once if the state Redis can evict locks, limits or queued tasks (issue 0071).
from building_blocks import cache as redis_roles  # noqa: E402

redis_roles.warn_if_state_evicts()
