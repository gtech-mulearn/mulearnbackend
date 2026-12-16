"""Internal routes of the integrations module, mounted at /api/v1/internal/integrations/ by
modules/internal_urls.py (issue 0101)."""

from django.urls import path

from modules.integrations.api import internal_views as views

urlpatterns = [
    path("heartbeat/", views.HeartbeatView.as_view()),
]
