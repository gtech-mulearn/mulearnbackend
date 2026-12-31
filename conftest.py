"""Root pytest conftest.

The db.* models are all `managed = False` and the project ships no migrations,
so Django has to be set up explicitly before any test module imports a model.
"""
import os

import django
import pytest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mulearnbackend.settings")
django.setup()


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_account_check: run the real account-state lookup (exists, not "
        "suspended) on every token check instead of the test stub",
    )


@pytest.fixture(autouse=True)
def _token_users_are_active(request, monkeypatch):
    """Every main token check also looks the user up (exists, not suspended:
    audit P1.1). Most tests sign tokens for users that are not in any database,
    and many run with no database at all, so the lookup answers "active" here.
    Tests of the lookup itself are marked real_account_check."""
    if request.node.get_closest_marker("real_account_check"):
        return
    from utils import permission

    monkeypatch.setattr(permission, "user_account_state", lambda user_id: "active")
