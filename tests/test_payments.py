from decimal import Decimal

import asyncio
import pytest

from payments import sol_to_lamports, _finalized_deposit


def test_sol_to_lamports_exact_precision():
    assert sol_to_lamports(Decimal("1.25")) == 1_250_000_000


def test_sol_to_lamports_rejects_sub_lamport_precision():
    with pytest.raises(ValueError):
        sol_to_lamports(Decimal("0.0000000001"))


def test_sol_to_lamports_rejects_non_positive():
    with pytest.raises(ValueError):
        sol_to_lamports(Decimal("0"))


def test_finalized_deposit_uses_destination_balance_delta(monkeypatch):
    monkeypatch.setenv('SOLANA_RPC_URL', 'https://rpc.example.invalid')
    class FakeResponse:
        def raise_for_status(self):
            pass
        def json(self):
            return {"result": {
                "transaction": {"message": {"accountKeys": [
                    {"pubkey": "sender"}, {"pubkey": "deposit-wallet"}
                ]}},
                "meta": {"err": None, "preBalances": [2_000_000_000, 0],
                         "postBalances": [1_000_000_000, 1_000_000_000]},
                "blockTime": 1_800_000_000,
            }}

    class FakeClient:
        async def post(self, *args, **kwargs):
            return FakeResponse()

    result = asyncio.run(_finalized_deposit(FakeClient(), "signature", "deposit-wallet"))
    assert result == (1_000_000_000, 1_800_000_000)


def test_finalized_deposit_ignores_failed_or_non_crediting_transaction(monkeypatch):
    monkeypatch.setenv('SOLANA_RPC_URL', 'https://rpc.example.invalid')
    class FakeResponse:
        def __init__(self, result):
            self.result = result
        def raise_for_status(self):
            pass
        def json(self):
            return {"result": self.result}

    class FakeClient:
        def __init__(self, result):
            self.result = result
        async def post(self, *args, **kwargs):
            return FakeResponse(self.result)

    failed = {"meta": {"err": {"InstructionError": [0, "Custom"]}}}
    no_credit = {
        "transaction": {"message": {"accountKeys": ["deposit-wallet"]}},
        "meta": {"err": None, "preBalances": [500], "postBalances": [400]},
    }
    assert asyncio.run(_finalized_deposit(FakeClient(failed), "sig", "deposit-wallet")) is None
    assert asyncio.run(_finalized_deposit(FakeClient(no_credit), "sig", "deposit-wallet")) is None
