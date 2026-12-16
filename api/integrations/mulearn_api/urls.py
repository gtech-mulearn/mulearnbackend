from django.urls import path  # noqa: F401  (kept for when a route is added back)

# muFIFA verify-task is switched off (2026-12-16, security audit H4/M5, P1.6).
# It answered "user does not exist" for a wrong muID + email pair, with no
# partner key and no throttle, so anyone could check who has an account.
# muFIFA does not use it any more. To bring it back, put it behind a partner
# key first and give the same answer for every unknown pair.
#
# from .views import ExternalTaskVerificationAPI
# path('verify-task/', ExternalTaskVerificationAPI.as_view(), name='external-verify-task'),

urlpatterns = []
