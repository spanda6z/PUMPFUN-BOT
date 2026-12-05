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



class _LifecyclePool:
    def __init__(self, pending):
        self.pending = pending
        self.executed = []

    async def fetch(self, query, *args):
        if "SELECT id,channel_message_id FROM promotions" in query:
            return self.pending
        return []

    async def execute(self, query, *args):
        self.executed.append((query, args))


class _Bot:
    def __init__(self, error=None):
        self.error = error
        self.edits = []

    async def edit_message_text(self, **kwargs):
        self.edits.append(kwargs)
        if self.error:
            raise self.error


class _LifecycleContext:
    def __init__(self, pool, bot):
        self.application = type(
            "Application", (), {"bot_data": {"db": pool}}
        )()
        self.bot = bot


def test_expired_promotion_edit_is_retried_until_telegram_acknowledges(monkeypatch):
    from promotions import promotion_lifecycle_job

    monkeypatch.setenv("TRENDING_CHANNEL_ID", "-100123")
    monkeypatch.setenv("ENABLE_PROMOTION_CHECKOUT", "false")
    pool = _LifecyclePool([{"id": "promo-1", "channel_message_id": 77}])
    bot = _Bot(error=RuntimeError("temporary Telegram error"))

    asyncio.run(promotion_lifecycle_job(_LifecycleContext(pool, bot)))

    assert len(bot.edits) == 1
    assert not any("expiry_edit_pending=FALSE" in query for query, _ in pool.executed)


def test_expired_promotion_edit_clears_retry_flag_after_success(monkeypatch):
    from promotions import promotion_lifecycle_job

    monkeypatch.setenv("TRENDING_CHANNEL_ID", "-100123")
    monkeypatch.setenv("ENABLE_PROMOTION_CHECKOUT", "false")
    pool = _LifecyclePool([{"id": "promo-2", "channel_message_id": 88}])
    bot = _Bot()

    asyncio.run(promotion_lifecycle_job(_LifecycleContext(pool, bot)))

    assert len(bot.edits) == 1
    assert any(
        "expiry_edit_pending=FALSE" in query and args == ("promo-2",)
        for query, args in pool.executed
    )
