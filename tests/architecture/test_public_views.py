"""Fitness function: every PublicAPIView subclass is listed in allowlists/public_views.txt (issue 0026).

A public endpoint is a security decision, so each one is named, with its reason, in a file reviewers see
change. The views are found by importing the root URLconf and every package under modules/, then
collecting the PublicAPIView subclasses defined at the top level of a non-test module.
"""

import importlib
import pkgutil
import sys
from pathlib import Path

import pytest
from django.conf import settings

import modules
from building_blocks.api import PublicAPIView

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


def _is_test_module(module_name: str) -> bool:
    return any(part in ("tests", "conftest") or part.startswith("test_") for part in module_name.split("."))


def _subclasses(cls: type) -> set[type]:
    found = set()
    for child in cls.__subclasses__():
        found |= {child} | _subclasses(child)
    return found


def public_views() -> set[str]:
    """The dotted path of every PublicAPIView subclass in the routed code and under modules/."""
    importlib.import_module(settings.ROOT_URLCONF)
    for info in pkgutil.walk_packages(modules.__path__, prefix="modules."):
        if not _is_test_module(info.name):
            importlib.import_module(info.name)
    found = set()
    for cls in _subclasses(PublicAPIView):
        module = sys.modules.get(cls.__module__)
        # Classes made inside functions (tests do this) aren't module attributes, so they're skipped.
        if module is not None and vars(module).get(cls.__name__) is cls and not _is_test_module(cls.__module__):
            found.add(f"{cls.__module__}.{cls.__qualname__}")
    return found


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


def test_test_modules_are_not_production_views():
    assert _is_test_module("building_blocks.tests.test_api_views")
    assert _is_test_module("tests.test_token_failure_parity")
    assert not _is_test_module("modules.events.api.views")
