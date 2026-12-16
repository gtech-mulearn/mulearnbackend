"""Every module's public API routes, mounted under /api/v1/ after the legacy routes (api/urls.py).

Add one line per module: path("<name>/", include("modules.<name>.api.urls")).
"""

from django.urls import include, path

urlpatterns = [
    path("contributions/", include("modules.contributions.api.urls")),
    path("integrations/", include("modules.integrations.api.urls")),
]
