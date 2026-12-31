from django.urls import path

from . import log_views, views

# CAT / Admin endpoints, under /api/v1/dashboard/campus/campus-score/.
urlpatterns = [
    path("review/", views.CampusReviewQueueAPI.as_view(), name="campus-score-review-queue"),
    path("review/<str:submission_id>/", views.CampusReviewDetailAPI.as_view(), name="campus-score-review-detail"),
    path(
        "review/<str:submission_id>/approve/",
        views.CampusReviewApproveAPI.as_view(),
        name="campus-score-review-approve",
    ),
    path(
        "review/<str:submission_id>/request-changes/",
        views.CampusReviewRequestChangesAPI.as_view(),
        name="campus-score-review-request-changes",
    ),
    path(
        "review/<str:submission_id>/reject/",
        views.CampusReviewRejectAPI.as_view(),
        name="campus-score-review-reject",
    ),
    path(
        "review/<str:submission_id>/revoke/",
        views.CampusReviewRevokeAPI.as_view(),
        name="campus-score-review-revoke",
    ),
    path("logs/", log_views.CampusSubmissionLogAPI.as_view(), name="campus-score-logs"),
]
