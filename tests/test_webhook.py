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


def test_uses_native_transfer_fallback():
    tx = {
        "type": "SWAP", "transactionError": None,
        "tokenTransfers": [{"mint": "mintA", "toUserAccount": "buyer", "tokenAmount": 10}],
        "nativeTransfers": [{"fromUserAccount": "buyer", "toUserAccount": "pool", "amount": 250000000}],
    }
    result = _buy_details(tx, "mintA")
    assert result is not None
    assert result["sol_amount"] == Decimal("0.25")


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
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    details = {
        "buyer": "123456789ABCDEFG",
        "sol_amount": Decimal("0.5"),
        "token_amount": Decimal("100"),
    }
    asyncio.run(webhook._send_buy_alert(
        -100, {"signature": "sig123"}, "mint<bad>", details, "<b>Group</b>"
    ))
    message = client.payload["text"]
    assert "<b>&lt;b&gt;Group&lt;/b&gt;</b>" in message
    assert "&lt;bad&gt;" in message
    assert "<b>Group</b> buy detected" not in message
