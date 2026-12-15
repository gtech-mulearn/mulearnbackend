"""Internal routes of the contributions module, mounted at /api/v1/internal/contributions/ by
modules/internal_urls.py (issue 0091). A hashtag in a path is percent-encoded: "#" is "%23"."""

from django.urls import path

from modules.contributions.api import internal_views as views

urlpatterns = [
    path("submissions/", views.SubmissionsView.as_view()),
    path("submissions/<str:submission_id>/peer-approve/", views.PeerApproveView.as_view()),
    path("submissions/<str:submission_id>/appraise/", views.AppraiseView.as_view()),
    path("entries/<str:entry_id>/reverse/", views.ReverseView.as_view()),
    path("penalties/", views.PenaltiesView.as_view()),
    path("tasks/by-hashtag/<str:hashtag>/", views.TaskByHashtagView.as_view()),
]
