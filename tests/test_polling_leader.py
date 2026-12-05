import asyncio

import pytest

from bot import POLLING_LEADER_LOCK_ID, acquire_polling_leadership


class FakeConnection:
    def __init__(self, acquired):
        self.acquired = acquired
        self.calls = []

    async def fetchval(self, query, lock_id):
        self.calls.append((query, lock_id))
        return self.acquired


class FakePool:
    def __init__(self, connection):
        self.connection = connection
        self.released = []

    async def acquire(self):
        return self.connection

    async def release(self, connection):
        self.released.append(connection)


def test_polling_leader_lock_is_held_for_successful_instance():
    connection = FakeConnection(True)
    pool = FakePool(connection)

    result = asyncio.run(acquire_polling_leadership(pool))

    assert result is connection
    assert connection.calls == [
        ("SELECT pg_try_advisory_lock($1)", POLLING_LEADER_LOCK_ID)
    ]
    assert pool.released == []


def test_second_polling_instance_is_rejected_and_connection_released():
    connection = FakeConnection(False)
    pool = FakePool(connection)

    with pytest.raises(RuntimeError, match="Another bot instance"):
        asyncio.run(acquire_polling_leadership(pool))

    assert pool.released == [connection]
