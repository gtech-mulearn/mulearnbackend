from django.urls import path

from . import views

# CVP task management (CAT / Admin), under /api/v1/dashboard/campus/campus-score/.
# The lead's list of open tasks is submission/'s cvp/open-tasks/.
urlpatterns = [
    path("cvp/tasks/", views.CvpTaskListCreateAPI.as_view(), name="campus-score-cvp-task-list-create"),
    path("cvp/tasks/<str:task_id>/", views.CvpTaskDetailAPI.as_view(), name="campus-score-cvp-task-detail"),
]
