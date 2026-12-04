import asyncio

import market


def _client(monkeypatch, pairs):
    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            return pairs

    class Client:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def get(self, url):
            assert url.endswith("/target-mint")
            return Response()

    monkeypatch.setattr(market.httpx, "AsyncClient", lambda **kwargs: Client())


def test_lookup_token_uses_requested_quote_token_metadata(monkeypatch):
    _client(monkeypatch, [{
        "baseToken": {"address": "base-mint", "name": "Base", "symbol": "BASE"},
        "quoteToken": {"address": "target-mint", "name": "Target", "symbol": "TGT"},
        "priceUsd": "2",
        "priceNative": "4",
        "marketCap": 100000,
        "liquidity": {"usd": 25000},
        "url": "https://dexscreener.com/solana/pair",
    }])
    token = asyncio.run(market.lookup_token("target-mint"))
    assert token["mint"] == "target-mint"
    assert token["name"] == "Target"
    assert token["symbol"] == "TGT"
    assert token["price_usd"] == 0.5
    assert token["market_cap_usd"] is None


def test_lookup_token_rejects_pairs_that_do_not_contain_requested_mint(monkeypatch):
    _client(monkeypatch, [{
        "baseToken": {"address": "other", "name": "Other", "symbol": "OTH"},
        "quoteToken": {"address": "SOL", "name": "Solana", "symbol": "SOL"},
        "liquidity": {"usd": 100000},
    }])
    assert asyncio.run(market.lookup_token("target-mint")) is None
