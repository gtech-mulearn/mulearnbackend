"""Security audit P1.3 (R1): the label that makes a view public.

The API is closed by default (P1.2): every view needs a valid login unless
it carries this label. Making a page public is therefore a visible, reviewed
change: the label says which methods are open, why, and any doubt still to
settle.

    @public_endpoint(reason="Public leaderboard")
    class StudentsLeaderboard(APIView): ...

    @public_endpoint("GET", reason="Anyone can read comics; writes need a login")
    class ComicListCreateAPI(APIView): ...

    @public_endpoint(reason="Partner proxy", review="H8: unauthenticated, parked")
    class WadhwaniAuthToken(APIView): ...

The label belongs to the class it decorates only. A subclass of a public view
is NOT public until it is labelled itself, so extending a public view can't
open a new page by accident.

api/dashboard/security_tests/test_route_defaults.py walks every URL and fails
if a route is open without this label, or the label is wrong.
"""
HTTP_HANDLERS = ("get", "post", "put", "patch", "delete")
_LABEL = "_public_endpoint"


def public_endpoint(*methods, reason, review=None):
    """Mark a view class public for `methods` (all its handlers when none are
    given). `reason` (why anyone may call it) is required; `review` records a
    doubt to settle later (a finding id, or what looks wrong)."""
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("public_endpoint needs a reason")
    if review is not None and (not isinstance(review, str) or not review.strip()):
        raise ValueError("public_endpoint review must be a non-empty string or None")

    def decorate(cls):
        if not isinstance(cls, type):
            raise TypeError("public_endpoint decorates a view class")
        defined = [m for m in HTTP_HANDLERS if callable(getattr(cls, m, None))]
        wanted = [str(m).lower() for m in methods] or defined
        unknown = [m for m in wanted if m not in HTTP_HANDLERS]
        if unknown:
            raise ValueError(f"{cls.__name__}: unknown HTTP methods {unknown}")
        missing = [m for m in wanted if m not in defined]
        if missing:
            raise ValueError(f"{cls.__name__} has no handler for {missing}")
        public = {m.upper() for m in wanted}
        if "GET" in public:
            public.add("HEAD")
        setattr(cls, _LABEL, {
            "methods": frozenset(public),
            "reason": reason.strip(),
            "review": review.strip() if review else None,
        })
        return cls

    return decorate


def public_label(view_or_class):
    """The label set on this exact class (never inherited), or None."""
    cls = view_or_class if isinstance(view_or_class, type) else type(view_or_class)
    return cls.__dict__.get(_LABEL)


def public_methods(view_or_class) -> frozenset:
    label = public_label(view_or_class)
    return label["methods"] if label else frozenset()
