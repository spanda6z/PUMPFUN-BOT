from decimal import Decimal

import asyncio
import pytest

from payments import (sol_to_lamports, _finalized_deposit, _wallet_cipher, classify_payment, verify_finalized_refund)
from datetime import datetime, timedelta, timezone
from cryptography.fernet import Fernet
from solders.keypair import Keypair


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
                "transaction": {"message": {
                    "accountKeys": [{"pubkey": "sender"}, {"pubkey": "deposit-wallet"}],
                    "instructions": [{
                        "program": "system",
                        "parsed": {"type": "transfer", "info": {
                            "source": "sender", "destination": "deposit-wallet",
                            "lamports": 1_000_000_000,
                        }},
                    }],
                }},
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


def test_solders_keypair_secret_bytes_encrypt_and_decrypt(monkeypatch):
    monkeypatch.setenv("WALLET_ENCRYPTION_KEY", Fernet.generate_key().decode())
    cipher = _wallet_cipher()
    keypair = Keypair()
    secret = keypair.to_bytes()
    assert len(secret) == 64
    assert cipher.decrypt(cipher.encrypt(secret)) == secret


def test_payment_status_classification_handles_deadline_and_amount():
    expiry = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    before = expiry - timedelta(minutes=1)
    after = expiry + timedelta(minutes=1)
    assert classify_payment(50, 100, before, expiry, now=before) == "underpaid"
    assert classify_payment(50, 100, before, expiry, now=after) == "expired"
    assert classify_payment(100, 100, before, expiry, now=after) == "paid"
    assert classify_payment(150, 100, before, expiry, now=before) == "overpaid"
    assert classify_payment(100, 100, after, expiry, now=after) == "late"



def test_verified_refund_requires_exact_recipient_credit_and_treasury_debit(monkeypatch):
    monkeypatch.setenv("SOLANA_RPC_URL", "https://rpc.example.invalid")

    class Response:
        def __init__(self, payload):
            self.payload = payload
        def raise_for_status(self):
            pass
        def json(self):
            return {"result": self.payload}

    class Client:
        def __init__(self, payload):
            self.payload = payload
        async def post(self, *args, **kwargs):
            return Response(self.payload)

    valid = {
        "transaction": {"message": {
            "accountKeys": [{"pubkey": "treasury"}, {"pubkey": "recipient"}],
            "instructions": [{
                "program": "system",
                "parsed": {"type": "transfer", "info": {
                    "source": "treasury", "destination": "recipient",
                    "lamports": 1_000_000_000,
                }},
            }],
        }},
        "meta": {"err": None, "preBalances": [2_000_000_000, 0],
                 "postBalances": [999_995_000, 1_000_000_000]},
        "blockTime": 1_800_000_000,
    }
    assert asyncio.run(verify_finalized_refund(
        Client(valid), "sig", "treasury", "recipient", 1_000_000_000
    )) == 1_800_000_000

    wrong_recipient_amount = {
        **valid, "meta": {**valid["meta"], "postBalances": [999_995_000, 999_999_999]}
    }
    assert asyncio.run(verify_finalized_refund(
        Client(wrong_recipient_amount), "sig", "treasury", "recipient", 1_000_000_000
    )) is None

    wrong_treasury = {
        **valid, "meta": {**valid["meta"], "postBalances": [2_000_000_000, 1_000_000_000]}
    }
    assert asyncio.run(verify_finalized_refund(
        Client(wrong_treasury), "sig", "treasury", "recipient", 1_000_000_000
    )) is None

    # A matching balance delta is not proof if the explicit transfer came
    # from another wallet and the treasury paid an unrelated transaction fee.
    unrelated_source = {
        **valid,
        "transaction": {"message": {
            "accountKeys": [{"pubkey": "treasury"}, {"pubkey": "recipient"}, {"pubkey": "attacker"}],
            "instructions": [{
                "program": "system",
                "parsed": {"type": "transfer", "info": {
                    "source": "attacker", "destination": "recipient",
                    "lamports": 1_000_000_000,
                }},
            }],
        }},
    }
    assert asyncio.run(verify_finalized_refund(
        Client(unrelated_source), "sig", "treasury", "recipient", 1_000_000_000
    )) is None

    wrong_transfer_amount = {
        **valid,
        "transaction": {"message": {
            **valid["transaction"]["message"],
            "instructions": [{
                "program": "system",
                "parsed": {"type": "transfer", "info": {
                    "source": "treasury", "destination": "recipient",
                    "lamports": 999_999_999,
                }},
            }],
        }},
    }
    assert asyncio.run(verify_finalized_refund(
        Client(wrong_transfer_amount), "sig", "treasury", "recipient", 1_000_000_000
    )) is None



def test_finalized_deposit_requires_explicit_transfer_and_credits_only_transfer_amount(monkeypatch):
    monkeypatch.setenv("SOLANA_RPC_URL", "https://rpc.example.invalid")

    class Response:
        def __init__(self, payload):
            self.payload = payload
        def raise_for_status(self):
            pass
        def json(self):
            return {"result": self.payload}

    class Client:
        def __init__(self, payload):
            self.payload = payload
        async def post(self, *args, **kwargs):
            return Response(self.payload)

    unrelated_credit = {
        "transaction": {"message": {"accountKeys": ["deposit-wallet"], "instructions": []}},
        "meta": {"err": None, "preBalances": [0], "postBalances": [2_000_000_000]},
        "blockTime": 1_800_000_000,
    }
    assert asyncio.run(_finalized_deposit(
        Client(unrelated_credit), "sig", "deposit-wallet"
    )) is None

    transfer_plus_unrelated_credit = {
        "transaction": {"message": {"accountKeys": ["sender", "deposit-wallet"], "instructions": [{
            "program": "system",
            "parsed": {"type": "transfer", "info": {
                "source": "sender", "destination": "deposit-wallet",
                "lamports": 1_000_000_000,
            }},
        }]}},
        "meta": {"err": None, "preBalances": [2_000_000_000, 0],
                 "postBalances": [1_000_000_000, 2_000_000_000]},
        "blockTime": 1_800_000_001,
    }
    assert asyncio.run(_finalized_deposit(
        Client(transfer_plus_unrelated_credit), "sig", "deposit-wallet"
    )) == (1_000_000_000, 1_800_000_001)

    insufficient_net_credit = {
        **transfer_plus_unrelated_credit,
        "meta": {"err": None, "preBalances": [2_000_000_000, 0],
                 "postBalances": [1_000_000_000, 999_999_999]},
    }
    assert asyncio.run(_finalized_deposit(
        Client(insufficient_net_credit), "sig", "deposit-wallet"
    )) is None



def test_late_deposit_does_not_downgrade_paid_order():
    from payments import _late_payment_review_status

    assert _late_payment_review_status("paid") == "paid"
    assert _late_payment_review_status("overpaid") == "overpaid"
    assert _late_payment_review_status("expired") == "late_payment_review"
    assert _late_payment_review_status("underpaid") == "late_payment_review"


def test_rpc_error_is_not_treated_as_payment_confirmation(monkeypatch):
    from payments import _rpc

    monkeypatch.setenv("SOLANA_RPC_URL", "https://rpc.example.invalid")

    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            return {"error": {"code": -32000, "message": "node unavailable"}}

    class Client:
        async def post(self, *args, **kwargs):
            return Response()

    with pytest.raises(RuntimeError, match="Solana RPC getTransaction failed"):
        asyncio.run(_rpc(Client(), "getTransaction", ["sig", {}]))



def test_configured_price_prefers_duration_matrix_and_falls_back_to_legacy():
    from payments import configured_price

    class Pool:
        def __init__(self, values):
            self.values = values
        async def fetchval(self, query, key):
            return self.values.get(key)

    matrix = Pool({"promo_price_boost_3h": "1.5", "promo_price_boost": "2.0"})
    assert asyncio.run(configured_price(matrix, "boost", 3)) == Decimal("1.5")
    assert asyncio.run(configured_price(matrix, "boost", 24)) == Decimal("2.0")
    assert asyncio.run(configured_price(matrix, "boost")) == Decimal("2.0")


def test_configured_price_rejects_unsupported_duration():
    from payments import configured_price

    class Pool:
        async def fetchval(self, query, key):
            return "1.0"

    with pytest.raises(ValueError, match="Unsupported promotion duration"):
        asyncio.run(configured_price(Pool(), "starter", 2))
