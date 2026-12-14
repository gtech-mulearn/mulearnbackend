from django.conf import settings
from django.urls import path, include

# app_name will help us do a reverse look-up  latter.
urlpatterns = [
    path('auth/', include('api.auth.urls')),
    path('register/', include('api.register.urls')),
    path('leaderboard/', include('api.leaderboard.urls')),
    path('dashboard/', include('api.dashboard.urls')),
    path('integrations/', include('api.integrations.urls')),
    path('url-shortener/', include('api.url_shortener.urls')),
    path('protected/', include('api.protected.urls')),
    path('hackathon/', include('api.hackathon.urls')),
    path('notification/', include('api.notification.urls')),
    path('push/', include('api.push.urls')),
    path('app/', include('api.mobile_app.urls')),
    path('public/', include('api.common.urls')),
    path('top100/', include('api.top100_coders.urls')),
    path('launchpad/', include('api.launchpad.urls')),
    path('donate/', include('api.donate.urls')),
    path('calendar/', include('api.calendar.urls')),
    path('muComics/', include('api.muComics.urls')),
    path('media/', include('api.media.urls')),
]

if settings.DEBUG:
    import debug_toolbar

    urlpatterns.append(path("__debug__/", include(debug_toolbar.urls)))

# Module routes go last, after every legacy include and the debug toolbar, so no module route can
# shadow a legacy one (issue 0023). Each module adds its own include in modules/urls.py.
urlpatterns.append(path("", include("modules.urls")))
