from decimal import Decimal

from webhook import _buy_details


def test_extracts_swap_buy_for_tracked_mint():
    tx = {
        "type": "SWAP",
        "transactionError": None,
        "feePayer": "buyer",
        "fee": 5000,
        "accountData": [{"account": "buyer", "nativeBalanceChange": -1_500_005_000}],
        "tokenTransfers": [{
            "mint": "mintA", "toUserAccount": "buyer", "tokenAmount": 2500
        }],
    }
    result = _buy_details(tx, "mintA")
    assert result is not None
    assert result["buyer"] == "buyer"
    assert result["sol_amount"] == Decimal("1.5")
    assert result["token_amount"] == Decimal("2500")


def test_ignores_sell_or_unrelated_mint():
    tx = {
        "type": "SWAP", "transactionError": None,
        "tokenTransfers": [{"mint": "mintA", "toUserAccount": "buyer", "tokenAmount": 1}],
    }
    assert _buy_details(tx, "mintB") is None


def test_ignores_failed_transaction():
    tx = {
        "type": "SWAP", "transactionError": {"InstructionError": [0, "Custom"]},
        "tokenTransfers": [{"mint": "mintA", "toUserAccount": "buyer", "tokenAmount": 1}],
    }
    assert _buy_details(tx, "mintA") is None

def test_ignores_sell_transaction_type():
    tx = {
        "type": "SELL", "transactionError": None,
        "tokenTransfers": [{"mint": "mintA", "toUserAccount": "pool", "tokenAmount": 10}],
        "accountData": [{"account": "pool", "nativeBalanceChange": 100000000}],
    }
    assert _buy_details(tx, "mintA") is None


def test_requires_positive_sol_spend():
    tx = {
        "type": "SWAP", "transactionError": None,
        "tokenTransfers": [{"mint": "mintA", "toUserAccount": "buyer", "tokenAmount": 10}],
        "accountData": [{"account": "buyer", "nativeBalanceChange": 0}],
    }
    assert _buy_details(tx, "mintA") is None


def test_does_not_treat_unrelated_native_transfer_as_swap_spend():
    tx = {
        "type": "SWAP", "transactionError": None,
        "tokenTransfers": [{"mint": "mintA", "toUserAccount": "buyer", "tokenAmount": 10}],
        "nativeTransfers": [{"fromUserAccount": "buyer", "toUserAccount": "pool", "amount": 250000000}],
    }
    assert _buy_details(tx, "mintA") is None


import asyncio


def test_process_transaction_records_observed_trending_buyer(monkeypatch):
    import webhook

    class FakePool:
        def __init__(self):
            self.executed = []

        async def fetchval(self, query, *args):
            if "trending_snapshots" in query:
                return True
            return False

        async def fetch(self, query, *args):
            return []

        async def execute(self, query, *args):
            self.executed.append((query, args))

    pool = FakePool()
    monkeypatch.setattr(webhook, "_pool", pool)
    tx = {
        "signature": "sig123",
        "type": "SWAP",
        "transactionError": None,
        "feePayer": "buyer",
        "fee": 5000,
        "accountData": [{"account": "buyer", "nativeBalanceChange": -100005000}],
        "tokenTransfers": [{"mint": "mintA", "toUserAccount": "buyer", "tokenAmount": 12}],
    }
    assert asyncio.run(webhook.process_transaction(tx)) == 0
    assert any("INSERT INTO trending_trade_events" in query for query, _ in pool.executed)

def test_buy_alert_escapes_untrusted_html_fields(monkeypatch):
    import webhook

    class FakeResponse:
        def raise_for_status(self):
            return None

    class FakeHTTP:
        payload = None

        async def post(self, url, json):
            self.payload = json
            return FakeResponse()

    client = FakeHTTP()
    monkeypatch.setattr(webhook, "_http", client)
    async def no_market(_mint):
        return None
    monkeypatch.setattr(webhook, "lookup_token", no_market)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    details = {
        "buyer": "123456789ABCDEFG",
        "sol_amount": Decimal("0.5"),
        "token_amount": Decimal("100"),
        "sol_amount_source": "wallet_balance_delta_estimate",
    }
    asyncio.run(webhook._send_buy_alert(
        -100, {"signature": "sig123"}, "mint<bad>", details, "TEST"
    ))
    message = client.payload["text"]
    # Missing market data must use an honest generic symbol, not the group title.
    assert "🥇 | <b>TOKEN</b>" in message
    assert "<b>TOKEN BUY DETECTED!</b>" in message
    assert "🟢 <b>TRENDING</b>" not in message
    assert "TRENDING #1" not in message
    assert "TEST" not in message
    assert "12345…CDEFG" in message
    assert "≈0.5 SOL" in message
    assert "Market cap: N/A" in message
    assert "Price: N/A" in message
    assert "Liquidity: N/A" in message
    assert len(client.payload["reply_markup"]["inline_keyboard"][0]) == 3


def test_group_alert_rate_limit_admission_is_atomic_and_retry_safe():
    import webhook

    class Transaction:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False

    class Connection:
        def __init__(self):
            self.events = set()
            self.recent = 0
        def transaction(self):
            return Transaction()
        async def execute(self, query, *args):
            if "INSERT INTO alert_rate_events" in query:
                self.events.add((args[0], args[1]))
        async def fetchval(self, query, *args):
            if "pg_advisory_xact_lock" in query:
                return None
            if "SELECT EXISTS" in query:
                return (args[0], args[1]) in self.events
            if "COUNT(*)" in query:
                return self.recent
            raise AssertionError(query)

    class Acquire:
        def __init__(self, conn):
            self.conn = conn
        async def __aenter__(self):
            return self.conn
        async def __aexit__(self, *args):
            return False

    class Pool:
        def __init__(self):
            self.conn = Connection()
        def acquire(self):
            return Acquire(self.conn)

    async def run():
        pool = Pool()
        assert await webhook._allow_group_alert(pool, "sig1", -100, 1)
        pool.conn.recent = 1
        assert await webhook._allow_group_alert(pool, "sig1", -100, 1)
        assert not await webhook._allow_group_alert(pool, "sig2", -100, 1)

    asyncio.run(run())


def test_pump_fun_bonding_curve_uses_structured_swap_input():
    tx = {
        "type": "SWAP",
        "source": "PUMP_FUN",
        "transactionError": None,
        "feePayer": "buyer",
        "fee": 10000,
        "tokenTransfers": [{
            "mint": "mintA", "toUserAccount": "buyer", "tokenAmount": "123.45"
        }],
        # Balance delta includes the network fee and account setup costs;
        # swap input isolates the actual SOL side of the trade.
        "accountData": [{
            "account": "buyer", "nativeBalanceChange": -525010000
        }],
        "events": {
            "swap": {
                "nativeInput": {"account": "buyer", "amount": -500000000}
            }
        },
    }
    result = _buy_details(tx, "mintA")
    assert result is not None
    assert result["buyer"] == "buyer"
    assert result["sol_amount"] == Decimal("0.5")
    assert result["token_amount"] == Decimal("123.45")


def test_pumpswap_buy_accepts_positive_native_input_amount():
    tx = {
        "type": "BUY",
        "source": "PUMP_AMM",
        "transactionError": None,
        "tokenTransfers": [{
            "mint": "mintA", "toUserAccount": "buyer", "tokenAmount": "42"
        }],
        "events": {
            "swap": {
                "nativeInput": {"account": "buyer", "amount": 250000000}
            }
        },
    }
    result = _buy_details(tx, "mintA")
    assert result is not None
    assert result["sol_amount"] == Decimal("0.25")
    assert result["token_amount"] == Decimal("42")


def test_ignores_swap_input_belonging_to_another_wallet():
    tx = {
        "type": "SWAP",
        "transactionError": None,
        "tokenTransfers": [{
            "mint": "mintA", "toUserAccount": "buyer", "tokenAmount": 42
        }],
        "events": {
            "swap": {
                "nativeInput": {"account": "other-wallet", "amount": 250000000}
            }
        },
    }
    result = _buy_details(tx, "mintA")
    assert result is None


def test_wallet_balance_fallback_is_marked_as_estimate():
    tx = {
        "type": "SWAP",
        "transactionError": None,
        "feePayer": "buyer",
        "fee": 5000,
        "accountData": [{"account": "buyer", "nativeBalanceChange": -100005000}],
        "tokenTransfers": [{
            "mint": "mintA", "toUserAccount": "buyer", "tokenAmount": "10"
        }],
    }
    result = _buy_details(tx, "mintA")
    assert result is not None
    assert result["sol_amount"] == Decimal("0.1")
    assert result["sol_amount_source"] == "wallet_balance_delta_estimate"


def test_structured_swap_input_is_marked_exact_source():
    tx = {
        "type": "BUY",
        "transactionError": None,
        "tokenTransfers": [{
            "mint": "mintA", "toUserAccount": "buyer", "tokenAmount": "10"
        }],
        "events": {"swap": {
            "nativeInput": {"account": "buyer", "amount": "125000000"}
        }},
    }
    result = _buy_details(tx, "mintA")
    assert result is not None
    assert result["sol_amount"] == Decimal("0.125")
    assert result["sol_amount_source"] == "swap_event"


def test_inbox_retry_backoff_is_bounded():
    from webhook import _retry_delay_seconds

    assert _retry_delay_seconds(1) == 1
    assert _retry_delay_seconds(2) == 2
    assert _retry_delay_seconds(5) == 16
    assert _retry_delay_seconds(20) == 900
