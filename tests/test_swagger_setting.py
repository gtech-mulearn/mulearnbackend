"""ENABLE_SWAGGER is read once, through typed configuration (issue 0020, drift fix F10).

settings.py reads it with config.get for SERVE_PERMISSIONS. mulearnbackend/urls.py used to read it a
second time with decouple's own bool cast, outside typed configuration. The two parse differently:
decouple refuses a value with surrounding spaces (" true "), which typed configuration accepts, so the
URLconf failed to import after startup validation had passed.
"""

import importlib
import importlib.util

import pytest
from django.urls import clear_url_caches

import mulearnbackend.urls


@pytest.fixture
def reload_urls(monkeypatch):
    """Reload the root URLconf with ENABLE_SWAGGER set to a value, then restore it."""

    def reload(value):
        monkeypatch.setenv("ENABLE_SWAGGER", value)
        module = importlib.reload(mulearnbackend.urls)
        clear_url_caches()
        return {getattr(pattern, "name", None) for pattern in module.urlpatterns}

    yield reload
    monkeypatch.undo()
    importlib.reload(mulearnbackend.urls)
    clear_url_caches()


@pytest.mark.parametrize("value", ["true", " true ", "y", "on", "1"])
def test_the_docs_routes_follow_every_true_value_typed_configuration_accepts(reload_urls, value):
    names = reload_urls(value)

    assert {"swagger-ui", "redoc"} <= names


@pytest.mark.parametrize("value", ["false", " false ", "n", "off", "0", ""])
def test_the_docs_routes_are_absent_for_every_false_value(reload_urls, value):
    names = reload_urls(value)

    assert not {"swagger-ui", "redoc"} & names


def test_the_urlconf_doesnt_read_the_environment_itself():
    source = importlib.util.find_spec("mulearnbackend.urls").origin

    with open(source, encoding="utf-8") as handle:
        text = handle.read()

    assert "decouple" not in text
    assert 'config.get("ENABLE_SWAGGER")' in text
