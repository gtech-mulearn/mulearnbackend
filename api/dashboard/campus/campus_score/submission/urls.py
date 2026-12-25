from django.urls import path

from . import linkable_views, member_views, views

# Campus Lead endpoints, under /api/v1/dashboard/campus/campus-score/.
urlpatterns = [
    path(
        "submissions/",
        views.CampusSubmissionListCreateAPI.as_view(),
        name="campus-score-submission-list-create",
    ),
    path(
        "submissions/<str:submission_id>/",
        views.CampusSubmissionDetailAPI.as_view(),
        name="campus-score-submission-detail",
    ),
    path(
        "submissions/<str:submission_id>/submit/",
        views.CampusSubmissionSubmitAPI.as_view(),
        name="campus-score-submission-submit",
    ),
    path(
        "submissions/<str:submission_id>/timeline/",
        views.CampusSubmissionTimelineAPI.as_view(),
        name="campus-score-submission-timeline",
    ),
    path(
        "members/search/",
        member_views.CampusMemberSearchAPI.as_view(),
        name="campus-score-member-search",
    ),
    path(
        "cvp/open-tasks/",
        linkable_views.CampusCvpOpenTasksAPI.as_view(),
        name="campus-score-cvp-open-tasks",
    ),
    path(
        "linkable/circle-meetings/",
        linkable_views.LinkableCircleMeetingsAPI.as_view(),
        name="campus-score-linkable-circle-meetings",
    ),
    path(
        "linkable/events/",
        linkable_views.LinkableEventsAPI.as_view(),
        name="campus-score-linkable-events",
    ),
]
