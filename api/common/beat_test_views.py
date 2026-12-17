"""Temporary public endpoint to read the celery beat test counter.

No auth: anyone can GET it. It only returns a number, nothing private.
Remove together with mu_celery/beat_test_cron.py once beat is confirmed.
"""
from django.core.cache import cache
from rest_framework.views import APIView

from mu_celery.beat_test_cron import BEAT_TEST_COUNT_KEY
from utils.response import CustomResponse
from utils.public_endpoint import public_endpoint


@public_endpoint(reason="Public counter")
class BeatTestCountAPI(APIView):
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        count = cache.get(BEAT_TEST_COUNT_KEY, 0)
        return CustomResponse(response={"count": count}).get_success_response()
