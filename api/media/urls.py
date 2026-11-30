from django.urls import path

from . import views

urlpatterns = [
    # Frontend (login JWT).
    path("uploads/", views.MediaUploadRequestAPI.as_view()),
    # Media worker only (X-Media-Service-Key header).
    path("internal/uploads/<str:upload_id>/complete/", views.MediaUploadCompleteAPI.as_view()),
    path("internal/<str:media_id>/resolve/", views.MediaResolveAPI.as_view()),
]
