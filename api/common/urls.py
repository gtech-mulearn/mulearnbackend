from django.urls import path

from .common_views import *
from .external_api_views import ExternalUserDetailsAPI
from .beat_test_views import BeatTestCountAPI
from . import common_views
from .college_details_views import CollegeDetailsAPI
from api.dashboard.company import job_views
from api.dashboard.ig import dash_ig_view
from api.dashboard.career_lab import career_lab_views
from api.dashboard.events.public_views import (
    PublicEventListAPI,
    PublicEventFeaturedAPI,
    PublicEventDetailAPI,
)

urlpatterns = [
    path('campus-details/<str:college_code>/', CollegeDetailsAPI.as_view()),
    path('lc-list', common_views.LcListAPI.as_view()),
    path('<str:circle_id>/lc-details/', common_views.LcDetailsAPI.as_view()),
    path('lc-dashboard/', common_views.LcDashboardAPI.as_view()),
    path('lc-report/', common_views.LcReportAPI.as_view()),
    path('college-wise-lc-report/', common_views.CollegeWiseLcReport.as_view()),
    path('college-wise-lc-report/csv/', common_views.CollegeWiseLcReportCSV.as_view()),
    path('lc-report/csv/', common_views.LcReportDownloadAPI.as_view()),
    path('lc-enrollment/', common_views.LearningCircleEnrollment.as_view()),
    path('lc-enrollment/csv/', common_views.LearningCircleEnrollmentCSV.as_view()),

    path('global-count/', common_views.GlobalCountAPI.as_view()),
    # The landing-page counters over cached HTTP, replacing the WebSocket (issue 0031).
    path('landing-stats/', common_views.LandingStatsAPI.as_view()),
    # Temporary: celery beat test counter (no auth).
    path('beat-test-count/', BeatTestCountAPI.as_view()),

    path('gta-sandshore/', common_views.GTASANDSHOREAPI.as_view()),
    path('profile-pic/<str:muid>/', common_views.UserProfilePicAPI.as_view()),
    path('list-ig/', common_views.ListIGAPI.as_view()),
    path('list-ig-top100/', common_views.ListTopIgUsersAPI.as_view()),
    path("list/levels/", common_views.ListAllLevelInfo.as_view()),

    path('leaderboard/top-100/', common_views.BekenAPI.as_view()),

    
    path("list/college/", common_views.LcCollegeAPI.as_view()),
    path("list/district/", common_views.LcDistrictAPI.as_view()),
    path("list/state/", common_views.LcStateAPI.as_view()),
    path("list/country/", common_views.LcCountryAPI.as_view()),
    path("external/user/", ExternalUserDetailsAPI.as_view()),
    path('jobs/', job_views.PublicJobAPI.as_view(), name='public-jobs-list'),
    path('ig/list/', dash_ig_view.PublicInterestGroupListApi.as_view()),
    path('ig/<str:pk>/', common_views.IGDetailAPI.as_view()),
    path('career-lab/ongoing/', career_lab_views.PublicOngoingHiringAPI.as_view(), name='public-career-lab-ongoing'),
    path('career-lab/previous/', career_lab_views.PublicPreviousHiringAPI.as_view(), name='public-career-lab-previous'),
    path('events/', PublicEventListAPI.as_view(), name='public-events-list'),
    path('events/featured/', PublicEventFeaturedAPI.as_view(), name='public-events-featured'),
    path('events/<str:event_id>/', PublicEventDetailAPI.as_view(), name='public-events-detail'),
]
