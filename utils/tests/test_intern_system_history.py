"""Cron events in intern_history are recorded as the system user (utils/intern_permissions.py).

intern_history.action_by is NOT NULL in db-scripts, so a row with no actor fails with error 1048 and
the tenure-end job (mu_celery/intern_cron.py) stops on the first ended intern. Building the row needs
no database: these tests run on the unit tier.
"""

from types import SimpleNamespace

from django.conf import settings

from utils.intern_permissions import system_history_row
from utils.types import InternActorRole, InternHistoryAction


def test_a_cron_history_row_is_recorded_as_the_system_user():
    link = SimpleNamespace(id="11111111-1111-4111-8111-111111111111", user_id="u-1", team_id="t-1")

    row = system_history_row(InternHistoryAction.TENURE_ENDED.value, link, new={"status": "INACTIVE"})

    assert row.action_by_id == settings.SYSTEM_ADMIN_ID
    assert row.action_by_role == InternActorRole.SYSTEM.value
    assert row.entity_id == link.id and row.user_id == "u-1" and row.team_id == "t-1"


def test_the_model_refuses_a_history_row_without_an_actor():
    from db.intern import InternHistory

    assert InternHistory._meta.get_field("action_by").null is False
