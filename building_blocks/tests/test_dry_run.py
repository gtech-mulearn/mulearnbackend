"""persistence.dry_run (issue 0091): a block whose transaction is always rolled back.

These need no table: they check the transaction and the command guard. That rows and outbox events
are rolled back is checked against MySQL (building_blocks/tests/mysql/test_dry_run.py).
"""

import pytest
from django.db import OperationalError, connection, transaction

from building_blocks.persistence import command as command_module
from building_blocks.persistence.command import CrossModuleTransaction, command
from building_blocks.persistence.dry_run import dry_run
from tests.command_callers import legacy_caller

# No outer transaction, as for a request. available_apps keeps the flush to building_blocks.
transactional = pytest.mark.django_db(transaction=True, available_apps=["building_blocks"])


@pytest.fixture
def strict(settings):
    settings.COMMAND_GUARD_STRICT = True


@pytest.fixture
def unlisted(monkeypatch):
    monkeypatch.setattr(command_module, "legacy_callers", lambda: frozenset())


@transactional
def test_what_the_block_defers_to_on_commit_never_runs():
    ran = []
    with dry_run():
        transaction.on_commit(lambda: ran.append("dry run"))
    with transaction.atomic():
        transaction.on_commit(lambda: ran.append("real"))

    assert ran == ["real"]
    assert not connection.in_atomic_block


@transactional
def test_an_error_in_the_block_propagates_and_nothing_commits():
    ran = []
    with pytest.raises(ValueError, match="probe"), dry_run():
        transaction.on_commit(lambda: ran.append("dry run"))
        raise ValueError("probe")

    assert ran == []
    assert not connection.in_atomic_block


@pytest.mark.django_db
def test_inside_another_transaction_only_the_block_is_rolled_back(django_capture_on_commit_callbacks):
    def kept():
        pass

    with django_capture_on_commit_callbacks() as callbacks:
        with dry_run():
            transaction.on_commit(lambda: None)
        transaction.on_commit(kept)

    assert callbacks == [kept]


@transactional
def test_a_command_in_the_block_runs_as_it_would_on_its_own(strict, unlisted):
    @command("events")
    def write():
        return [getattr(block, command_module.DRY_RUN_MARK, False) for block in connection.atomic_blocks]

    with dry_run():
        blocks = write()

    assert blocks == [True, False]  # the dry run's, then the command's own savepoint


@transactional
def test_a_dry_run_inside_a_legacy_transaction_is_still_inside_one(strict, unlisted):
    @command("events")
    def write():
        return "ran"

    def dry():
        with dry_run():
            return write()

    with pytest.raises(CrossModuleTransaction, match="tests/command_callers.py::legacy_caller"):
        legacy_caller(dry)


@pytest.mark.django_db
def test_a_command_may_not_open_one(strict):
    @command("events")
    def write():
        with dry_run():
            pass

    with pytest.raises(RuntimeError, match="inside a command"):
        write()


@transactional
def test_a_deadlock_in_the_block_isnt_retried(strict):
    calls = []

    @command("events")
    def write():
        calls.append(1)
        raise OperationalError(1213, "Deadlock found when trying to get lock; try restarting transaction")

    with pytest.raises(OperationalError), dry_run():
        write()

    assert calls == [1]
