from django.urls import path
from . import tasks_views

urlpatterns = [
    path("", tasks_views.ManageInternTaskAPI.as_view(), name="manage-intern-task-list-create"),
    path("questionnaire/", tasks_views.InternTaskQuestionnaireAPI.as_view(), name="intern-task-questionnaire"),
    path("by-intern/<str:muid>/", tasks_views.ManageInternTasksByInternAPI.as_view(), name="manage-intern-tasks-by-intern"),
    path("<str:task_id>/verify/", tasks_views.ManageInternTaskVerifyAPI.as_view(), name="manage-intern-task-verify"),
    path("<str:task_id>/send-back/", tasks_views.ManageInternTaskSendBackAPI.as_view(), name="manage-intern-task-send-back"),
    path("<str:task_id>/", tasks_views.ManageInternTaskAPI.as_view(), name="manage-intern-task-update-delete"),
]
