"""persistence.dry_run against MySQL (issue 0091): the rows a block writes, its outbox events
included, are never committed, and the locks it takes are held until its rollback.

transaction=True, so the block's transaction is the real, outermost one, as in a request.
outbox_event is unmanaged, which Django's flush skips, so each test starts and ends with an empty
outbox (this is the throwaway test database).
"""

import threading
from dataclasses import dataclass

import pytest
from django.db import OperationalError, connection, transaction

from building_blocks.messaging import outbox
from building_blocks.messaging.events import IntegrationEvent
from building_blocks.messaging.models import OutboxEvent
from building_blocks.persistence.command import command
from building_blocks.persistence.dry_run import dry_run

pytestmark = [pytest.mark.mysql, pytest.mark.django_db(transaction=True, available_apps=["building_blocks"])]

LOCK_NOWAIT = 3572  # MySQL ER_LOCK_NOWAIT


@dataclass(frozen=True)
class Probed(IntegrationEvent):
    EVENT_TYPE = "dry_run_probe.probed"
    VERSION = 1
    PRODUCER = "dry_run_probe"

    number: int


@pytest.fixture(autouse=True)
def empty_outbox():
    OutboxEvent.objects.all().delete()
    yield
    OutboxEvent.objects.all().delete()


@command("building_blocks")
def publish(number: int) -> str:
    event = Probed(aggregate_type="probe", aggregate_id=f"p-{number}", number=number)
    outbox.publish(event)
    return event.event_id


def test_the_rows_a_block_writes_are_never_committed():
    with dry_run():
        event_id = publish(1)
        assert OutboxEvent.objects.filter(event_id=event_id).exists()  # visible inside the block

    assert not OutboxEvent.objects.exists()
    assert not connection.in_atomic_block


def test_a_real_write_after_a_dry_run_commits():
    with dry_run():
        publish(1)
    event_id = publish(2)

    assert list(OutboxEvent.objects.values_list("event_id", flat=True)) == [event_id]


def test_the_locks_a_block_takes_are_held_until_its_rollback():
    event_id = publish(1)  # committed: the command opens its own transaction
    seen = {}

    def try_lock():
        try:
            with transaction.atomic():
                OutboxEvent.objects.select_for_update(nowait=True).filter(event_id=event_id).exists()
            seen["locked"] = False
        except OperationalError as error:
            seen["locked"] = error.args[0] == LOCK_NOWAIT
        finally:
            connection.close()

    with dry_run():
        OutboxEvent.objects.select_for_update().filter(event_id=event_id).exists()
        other = threading.Thread(target=try_lock)
        other.start()
        other.join(10)

    assert seen == {"locked": True}
