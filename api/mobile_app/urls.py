from django.urls import path

from . import views

urlpatterns = [
    path("version/", views.AppVersionAPI.as_view(), name="app-version"),
]
