"""Exercise the shared quota boundary with real PostgreSQL transactions."""

import pytest

from test_send_pacing_postgres import pg_sending
from test_delivery_policy import (
    test_last_daily_slot_is_atomic_across_mailboxes as assert_last_slot,
)


@pytest.mark.postgres
def test_two_mailboxes_compete_for_one_global_slot(pg_sending):
    app, client, owner = pg_sending
    assert_last_slot((app, client, owner, None, None))
