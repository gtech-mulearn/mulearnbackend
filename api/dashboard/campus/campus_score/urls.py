from django.urls import include, path

# Campus Submission & Scoring, mounted at /api/v1/dashboard/campus/campus-score/.
# Each area keeps its own routes; all share this prefix.
urlpatterns = [
    path("", include("api.dashboard.campus.campus_score.submission.urls")),
    path("", include("api.dashboard.campus.campus_score.reviewer.urls")),
    path("", include("api.dashboard.campus.campus_score.cvp.urls")),
]
