"""Internal routes and internal views go together (issue 0090).

Every view routed under /api/v1/internal/ is an InternalAPIView, so a service-to-service route never
answers a token caller, and every InternalAPIView is routed only there, so a reader of a URL knows
who may call it. The internal routes are mounted before the legacy /api/v1/ include, so no legacy
route can answer for them.
"""

from django.conf import settings
from django.urls import URLPattern, URLResolver, get_resolver, include, path, re_path
from rest_framework.views import APIView

from building_blocks.api import InternalAPIView, MuLearnAPIView

INTERNAL_PREFIX = "api/v1/internal/"


def _view_class(pattern: URLPattern):
    callback = pattern.callback
    return getattr(callback, "view_class", None) or getattr(callback, "cls", None)


def routes(patterns, prefix: str = ""):
    """(route, view class or None) for every URL pattern, with its full route."""
    for pattern in patterns:
        route = prefix + str(pattern.pattern).lstrip("^")
        if isinstance(pattern, URLResolver):
            yield from routes(pattern.url_patterns, route)
        else:
            yield route, _view_class(pattern)


def route_problems(patterns) -> list[str]:
    """One line per route that breaks the rule; empty when every route follows it."""
    found = []
    for route, view in routes(patterns):
        internal_route = route.startswith(INTERNAL_PREFIX)
        internal_view = isinstance(view, type) and issubclass(view, InternalAPIView)
        name = getattr(view, "__qualname__", "a function view")
        if internal_route and not internal_view:
            found.append(f"{route}: {name} is under {INTERNAL_PREFIX} but isn't an InternalAPIView")
        elif internal_view and not internal_route:
            found.append(f"{route}: {name} is an InternalAPIView routed outside {INTERNAL_PREFIX}")
    return found


def test_every_route_follows_the_rule():
    found = route_problems(get_resolver(settings.ROOT_URLCONF).url_patterns)

    assert not found, "\n".join(found)


def test_the_internal_routes_are_mounted_before_the_legacy_ones():
    import mulearnbackend.urls

    mounted = [str(pattern.pattern) for pattern in mulearnbackend.urls.urlpatterns]

    assert mounted.index(INTERNAL_PREFIX) < mounted.index("api/v1/")
    internal = mulearnbackend.urls.urlpatterns[mounted.index(INTERNAL_PREFIX)]
    assert internal.urlconf_name.__name__ == "modules.internal_urls"


class Probe(InternalAPIView):
    required_scope = "probe.read"


class Profile(MuLearnAPIView):
    pass


class Legacy(APIView):
    pass


def legacy_function(request):
    return None


def test_planted_routes_that_break_the_rule_are_reported():
    internal = [path("probe/", Probe.as_view()), path("profile/", Profile.as_view()), path("old/", legacy_function)]
    outside = [path("probe/", Probe.as_view()), path("legacy/", Legacy.as_view())]
    patterns = [path(INTERNAL_PREFIX, include(internal)), path("api/v1/", include(outside))]

    assert route_problems(patterns) == [
        "api/v1/internal/profile/: Profile is under api/v1/internal/ but isn't an InternalAPIView",
        "api/v1/internal/old/: a function view is under api/v1/internal/ but isn't an InternalAPIView",
        "api/v1/probe/: Probe is an InternalAPIView routed outside api/v1/internal/",
    ]


def test_a_regex_route_is_read_without_its_anchor():
    assert route_problems([re_path(r"^api/v1/internal/profile/$", Profile.as_view())]) == [
        "api/v1/internal/profile/$: Profile is under api/v1/internal/ but isn't an InternalAPIView"
    ]
