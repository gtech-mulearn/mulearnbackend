"""
WSGI config for mulearnbackend project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/4.1/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'mulearnbackend.settings')

application = get_wsgi_application()

# Warn once if the state Redis can evict locks, limits or queued tasks (issue 0071).
from building_blocks import cache as redis_roles  # noqa: E402

redis_roles.warn_if_state_evicts()
