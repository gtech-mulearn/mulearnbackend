from django.urls import path
from .feature_views import AppVersionSettingsAPI, GritMeterToggleAPI

urlpatterns = [
    path("grit-meter/", GritMeterToggleAPI.as_view()),
    path("app-version/", AppVersionSettingsAPI.as_view()),
]
