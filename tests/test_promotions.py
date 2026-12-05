"""Paid promotion lifecycle safety tests."""
import asyncio

from promotions import _reserve_next


class _Transaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _Connection:
    def __init__(self, capacity=2):
        self.capacity = capacity
        self.queries = []

    def transaction(self):
        return _Transaction()

    async def execute(self, query, *args):
        self.queries.append((query, args))

    async def fetchval(self, query, *args):
        self.queries.append((query, args))
        if "SELECT value FROM app_settings" in query:
            return str(self.capacity)
        if "SELECT COUNT(*) FROM promotions" in query:
            return 0
        raise AssertionError(query)

    async def fetchrow(self, query, *args):
        self.queries.append((query, args))
        return None


class _Acquire:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, *args):
        return False


class _Pool:
    def __init__(self, capacity=2):
        self.connection = _Connection(capacity)

    def acquire(self):
        return _Acquire(self.connection)


def test_only_fully_paid_orders_are_eligible_for_sponsored_publishing():
    pool = _Pool()
    result = asyncio.run(_reserve_next(pool, "starter"))
    assert result is None
    reservation_sql = next(
        query for query, _ in pool.connection.queries if "UPDATE promotions" in query
    )
    assert "o.status='paid'" in reservation_sql
    assert "late_payment_review" not in reservation_sql
    assert "payment_review" not in reservation_sql


def test_zero_capacity_does_not_reserve_or_publish():
    pool = _Pool(capacity=0)
    assert asyncio.run(_reserve_next(pool, "starter")) is None
    assert not any("UPDATE promotions" in query for query, _ in pool.connection.queries)
