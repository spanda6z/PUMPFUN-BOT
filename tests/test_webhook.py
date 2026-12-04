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
