from django.urls import path

from . import appraisal_views

urlpatterns = [
    path("", appraisal_views.InternAppraisalQueueAPI.as_view(), name="intern-appraisal-queue"),
    path("bulk-approve/", appraisal_views.InternAppraisalBulkApproveAPI.as_view(), name="intern-appraisal-bulk-approve"),
    path("lead-report/", appraisal_views.InternAppraisalLeadReportAPI.as_view(), name="intern-appraisal-lead-report"),
    path("overdue-count/", appraisal_views.InternAppraisalOverdueCountAPI.as_view(), name="intern-appraisal-overdue-count"),
    path("<str:task_id>/approve/", appraisal_views.InternAppraisalApproveAPI.as_view(), name="intern-appraisal-approve"),
    path("<str:task_id>/return/", appraisal_views.InternAppraisalReturnAPI.as_view(), name="intern-appraisal-return"),
    path("<str:task_id>/revert/", appraisal_views.InternAppraisalRevertAPI.as_view(), name="intern-appraisal-revert"),
]
