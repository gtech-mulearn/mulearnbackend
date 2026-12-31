import os

from celery import Celery

# Set the default Django settings module for the 'celery' program.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mulearnbackend.settings")

app = Celery(
    "mulearnbackend",
    include=[
        "mu_celery.alumni_cron",
        "mu_celery.intern_cron",
        "mu_celery.org_aggregates_cron",
        "mu_celery.campus_score_cron",
        "mu_celery.learning_circle_aggregates_cron",
        "mu_celery.push_tasks",
        "mu_celery.media_cleanup",
        "mu_celery.beat_test_cron",
    ],
)

# Using a string here means the worker doesn't have to serialize
# the configuration object to child processes.
# - namespace='CELERY' means all celery-related configuration keys
#   should have a `CELERY_` prefix.
app.config_from_object("django.conf:settings", namespace="CELERY")

# Load task modules from all registered Django apps.
app.autodiscover_tasks()
