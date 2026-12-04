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
