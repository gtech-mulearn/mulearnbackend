"""Record the tasks safe_enqueue and send_on_commit send, in place of the broker (issue 0070).

    with sent_tasks() as sent:
        ...the request...
    assert sent == [Sent(task.name, [...], {...}, in_transaction=False)]

in_transaction is True for a task sent before its transaction committed. With refuse, every send
fails with that exception, as a broker that is down would.
"""

from contextlib import contextmanager
from dataclasses import dataclass
from unittest import mock

from django.db import transaction


@dataclass
class Sent:
    task: str
    args: list
    kwargs: dict
    in_transaction: bool


@contextmanager
def sent_tasks(refuse: Exception | None = None):
    sent: list[Sent] = []

    def send(task, *, args, kwargs=None, **options):
        if refuse is not None:
            raise refuse
        sent.append(Sent(task.name, args, kwargs or {}, transaction.get_connection().in_atomic_block))

    with mock.patch("building_blocks.messaging.relay.send_bounded", side_effect=send):
        yield sent
