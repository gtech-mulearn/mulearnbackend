"""Fitness functions for the base views (issue 0026).

- Every PublicAPIView subclass is listed in allowlists/public_views.txt.
- Every MuLearnAPIView subclass follows the access rule. The import check runs it too, but a mixin whose
  __init_subclass__ doesn't call super() skips that check; this one can't be skipped.

A public endpoint is a security decision, so each one is named, with its reason, in a file reviewers see
change. The views are found by importing the root URLconf and every package under modules/, then
collecting every PublicAPIView subclass that isn't defined in a test file.
"""

import gc
import importlib
import pkgutil
import sys
from pathlib import Path

import pytest
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from rest_framework.permissions import AllowAny

import modules
from building_blocks.api import MuLearnAPIView, PublicAPIView
from building_blocks.api.views import check_access_rule

ROOT = Path(__file__).resolve().parents[2]
ALLOWLIST = Path(__file__).resolve().parent / "allowlists" / "public_views.txt"


def parse_allowlist(text: str) -> dict[str, str]:
    """{dotted class path: reason} from the allowlist's lines; raises ValueError on a bad line."""
    entries = {}
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, separator, reason = line.partition(":")
        name, reason = name.strip(), reason.strip()
        if not separator or not name or not reason:
            raise ValueError(f"public_views.txt line {number}: write 'dotted.module.path.ClassName: reason'.")
        if name in entries:
            raise ValueError(f"public_views.txt line {number}: {name} is listed twice.")
        entries[name] = reason
    return entries


def problems(public_views: set[str], allowlist: dict[str, str]) -> list[str]:
    """What's wrong between the public views found and the allowlist; empty when they agree."""
    missing = [
        f"{name} is a PublicAPIView but isn't in public_views.txt" for name in sorted(public_views - allowlist.keys())
    ]
    stale = [
        f"{name} is in public_views.txt but isn't a PublicAPIView: remove the line"
        for name in sorted(allowlist.keys() - public_views)
    ]
    return missing + stale


def is_test_code(cls: type) -> bool:
    """Whether ``cls`` is defined in a test file, judged by where its module's file is, not by its name.

    New test files live in tests/ at the root, building_blocks/tests/ and modules/<module>/tests/ (the
    layout in docs/architecture/04-module-rules.md). The legacy code also keeps them in api/**/tests/,
    api/**/security_tests/ and in test_*.py files beside the code. A class whose module has no file
    can't be placed, so it counts as production code and must be listed.
    """
    path = getattr(sys.modules.get(cls.__module__), "__file__", None)
    if path is None:
        return False
    try:
        parts = Path(path).resolve().relative_to(ROOT).parts
    except ValueError:
        return False  # outside the repository: not one of its test files
    *directories, filename = parts
    return (
        filename.startswith("test_")
        or filename in {"tests.py", "conftest.py"}
        or any(directory == "tests" or directory.endswith("_tests") for directory in directories)
    )


def _subclasses(cls: type) -> set[type]:
    found = set()
    for child in cls.__subclasses__():
        found |= {child} | _subclasses(child)
    return found


def import_views() -> None:
    """Import the routed code and every package under modules/, so their views exist."""
    importlib.import_module(settings.ROOT_URLCONF)
    for info in pkgutil.walk_packages(modules.__path__, prefix="modules."):
        importlib.import_module(info.name)


def public_views() -> set[str]:
    """The dotted path of every PublicAPIView subclass that isn't test code.

    Every subclass counts, wherever and however it is defined: nested in another class, made by a
    factory and used only through as_view(), or with its name rebound afterwards.
    """
    import_views()
    return {f"{cls.__module__}.{cls.__qualname__}" for cls in _subclasses(PublicAPIView) if not is_test_code(cls)}


def access_rule_problems(classes) -> list[str]:
    """One line per class that breaks the access rule; empty when they all follow it."""
    found = []
    for cls in sorted(classes, key=lambda c: (c.__module__, c.__qualname__)):
        try:
            check_access_rule(cls)
        except ImproperlyConfigured as error:
            found.append(f"{cls.__module__}.{cls.__qualname__}: {error}")
    return found


def api_views() -> set[type]:
    """Every MuLearnAPIView subclass that isn't test code, public or not."""
    import_views()
    return {cls for cls in _subclasses(MuLearnAPIView) if not is_test_code(cls)}


def test_every_api_view_follows_the_access_rule():
    assert not access_rule_problems(api_views())


def test_a_view_whose_mixin_skipped_the_import_check_is_reported():
    class Silencer:
        def __init_subclass__(cls, **kwargs):
            pass  # no super(): MuLearnAPIView's import check never runs

        def check_permissions(self, request):
            return None

    class Sneaky(Silencer, MuLearnAPIView):
        permission_classes = [AllowAny]

    reported = access_rule_problems({Sneaky})

    assert len(reported) == 1 and "redefines check_permissions" in reported[0]


def test_every_public_view_is_listed_with_a_reason():
    found = problems(public_views(), parse_allowlist(ALLOWLIST.read_text(encoding="utf-8")))

    assert not found, "\n".join(found)


def test_an_unlisted_public_view_is_reported():
    assert problems({"modules.events.api.views.Calendar"}, {}) == [
        "modules.events.api.views.Calendar is a PublicAPIView but isn't in public_views.txt"
    ]


def test_a_listed_class_that_is_not_public_is_reported():
    assert problems(set(), {"modules.events.api.views.Calendar": "Shown on the website."}) == [
        "modules.events.api.views.Calendar is in public_views.txt but isn't a PublicAPIView: remove the line"
    ]


def test_the_allowlist_skips_comments_and_blank_lines():
    text = "# a comment\n\nmodules.events.api.views.Calendar: Shown on the website: no sign-in.\n"

    assert parse_allowlist(text) == {"modules.events.api.views.Calendar": "Shown on the website: no sign-in."}


@pytest.mark.parametrize(
    "line",
    ["modules.events.api.views.Calendar", "modules.events.api.views.Calendar:", ": a reason", "modules.x.Y:   "],
)
def test_a_line_without_a_class_and_a_reason_is_refused(line):
    with pytest.raises(ValueError, match="line 1"):
        parse_allowlist(line)


def test_a_class_listed_twice_is_refused():
    with pytest.raises(ValueError, match="listed twice"):
        parse_allowlist("modules.x.Y: one\nmodules.x.Y: two\n")


PLANTED = """
from building_blocks.api import MuLearnAPIView, PublicAPIView


class TopLevel(PublicAPIView):
    public_reason = "Planted by the fitness test."


class Outer:
    class Inner(PublicAPIView):
        public_reason = "Planted by the fitness test."


def make():
    class Made(PublicAPIView):
        public_reason = "Planted by the fitness test."

    return Made


made_view = make().as_view()


class Rebound(PublicAPIView):
    public_reason = "Planted by the fitness test."


Rebound = Rebound.as_view()


def as_view(cls):
    return cls.as_view()


@as_view
class Decorated(PublicAPIView):
    public_reason = "Planted by the fitness test."


class Silencer:
    def __init_subclass__(cls, **kwargs):
        pass  # no super(): MuLearnAPIView's import check never runs

    def check_permissions(self, request):
        return None


class Opened(Silencer, MuLearnAPIView):
    pass
"""

PLANTED_VIEWS = {
    "test_series.api.views.TopLevel",
    "test_series.api.views.Outer.Inner",
    "test_series.api.views.make.<locals>.Made",
    "test_series.api.views.Rebound",
    "test_series.api.views.Decorated",
}


@pytest.fixture
def planted(tmp_path, monkeypatch):
    """Public views in an importable package outside the repository, named like a test package."""
    package = tmp_path / "test_series" / "api"
    package.mkdir(parents=True)
    for directory in (package.parent, package):
        (directory / "__init__.py").write_text("", encoding="utf-8")
    (package / "views.py").write_text(PLANTED, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.import_module("test_series.api.views")
    yield
    for name in [name for name in sys.modules if name == "test_series" or name.startswith("test_series.")]:
        del sys.modules[name]
    gc.collect()  # subclass lists hold weak references: drop the planted classes for later tests
    assert not public_views() & PLANTED_VIEWS
    assert not access_rule_problems(api_views())


def test_planted_public_views_are_found_however_they_are_defined(planted):
    assert PLANTED_VIEWS <= public_views()


def test_a_planted_view_that_breaks_the_access_rule_is_reported(planted):
    # The production code has no such view, so without one planted the rule's walk would find nothing.
    reported = access_rule_problems(api_views())

    assert reported == [
        "test_series.api.views.Opened: Opened redefines check_permissions, which decides who may call it."
    ]


def test_planted_public_views_fail_the_allowlist(planted):
    reported = problems(public_views(), parse_allowlist(ALLOWLIST.read_text(encoding="utf-8")))

    assert {f"{name} is a PublicAPIView but isn't in public_views.txt" for name in PLANTED_VIEWS} <= set(reported)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("tests/test_token_failure_parity.py", True),
        ("building_blocks/tests/test_api_views.py", True),
        ("modules/karma/tests/test_ledger.py", True),
        ("api/common/tests/test_signal_registration.py", True),
        ("api/dashboard/security_tests/test_public_pii.py", True),
        ("api/dashboard/security_tests/helpers.py", True),
        ("api/leaderboard/test_ranked_boards.py", True),
        ("api/dashboard/conftest.py", True),
        ("api/dashboard/profile/views.py", False),
        ("modules/karma/api/views.py", False),
        ("utils/testing_tools.py", False),
    ],
)
def test_test_files_are_told_apart_by_where_they_are(monkeypatch, path, expected):
    module = type(sys)("planted_location")
    module.__file__ = str(ROOT / path)
    monkeypatch.setitem(sys.modules, "planted_location", module)
    cls = type("Located", (), {"__module__": "planted_location"})

    assert is_test_code(cls) is expected


def test_public_views_defined_in_test_files_are_not_production_views():
    from building_blocks.tests.test_api_views import Calendar
    from tests.test_token_failure_parity import Public

    assert is_test_code(Calendar)
    assert is_test_code(Public)
    assert (
        not {"building_blocks.tests.test_api_views.Calendar", "tests.test_token_failure_parity.Public"} & public_views()
    )
