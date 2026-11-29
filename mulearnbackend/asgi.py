"""
ASGI config for mulearnbackend project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/4.1/howto/deployment/asgi/
"""

import os
import django

from django.core.asgi import get_asgi_application
from channels.routing import ProtocolTypeRouter, URLRouter

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'mulearnbackend.settings')
django.setup()

from .routing import urlpatterns
from building_blocks import cache as redis_roles

application = ProtocolTypeRouter({
    'http': get_asgi_application(),
    'websocket': URLRouter(
            urlpatterns,
        )
})

# Warn once if the state Redis can evict locks, limits or queued tasks (issue 0071).
redis_roles.warn_if_state_evicts()
