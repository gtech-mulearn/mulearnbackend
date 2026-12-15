import uuid

import pytest

from building_blocks import clock
from modules.contributions import public
from modules.contributions.tests.services.support import audit, balance, insert


@pytest.fixture
def wallets():
    """Opens wallets, and checks each against the ledger when the test ends."""
    opened = []

    def open_wallet(user_id, karma=0):
        insert(
            "wallet", id=str(uuid.uuid4()), user_id=user_id, karma=karma, karma_last_updated_at=clock.now(), **audit()
        )
        opened.append(user_id)

    yield open_wallet
    for user_id in opened:
        assert balance(user_id) == public.ledger_balance(user_id), f"wallet {user_id} drifted from its ledger"
