"""Service-to-service routes, mounted at /api/v1/internal/ (issue 0090), one include per module:
path("<name>/", include("modules.<name>.api.internal_urls")).

Every view routed here is an InternalAPIView, and no InternalAPIView is routed anywhere else
(tests/architecture/test_internal_views.py).
"""

from django.urls import include, path

urlpatterns = [
    path("contributions/", include("modules.contributions.api.internal_urls")),
    path("integrations/", include("modules.integrations.api.internal_urls")),
]
