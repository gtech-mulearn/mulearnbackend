"""mulearnbackend URL Configuration

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/4.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from django.conf import settings
from django.urls import path, include, re_path
from utils.media_serving import serve_media
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularRedocView,
    SpectacularSwaggerView,
)
from building_blocks import config

urlpatterns = [
    # Load balancer health checks, outside /api/v1/ and without authentication (building_blocks/health).
    path("healthz/", include("building_blocks.health.urls")),
    # path('admin/', admin.site.urls),
    # Service-to-service routes, for service clients only (InternalAPIView, issue 0090). Before api/v1/,
    # so no legacy route can answer for them.
    path("api/v1/internal/", include("modules.internal_urls")),
    path("api/v1/", include("api.urls")),
    re_path(
        r"^muback-media/(?P<path>.*)$", serve_media, {"document_root": settings.MEDIA_ROOT}
    ),
    # OpenAPI Schema
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
]

# Read through typed configuration (mulearnbackend/config_settings.py), as settings.py reads it for
# SERVE_PERMISSIONS, so both always agree on the value.
if config.get("ENABLE_SWAGGER"):
    urlpatterns += [
        path(
            "api/docs/",
            SpectacularSwaggerView.as_view(url_name="schema"),
            name="swagger-ui",
        ),
        path(
            "api/redoc/",
            SpectacularRedocView.as_view(url_name="schema"),
            name="redoc",
        ),
    ]


# urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)

# Django renders an unhandled error as a JSON envelope (issue 0019), after the error-log middleware
# has recorded it.
handler500 = "building_blocks.api.exceptions.server_error"
