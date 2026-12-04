from trending import _gecko_pool_mints, normalize_pair, organic_score


def sample_pair():
    return {
        "chainId": "solana",
        "baseToken": {"address": "mintA", "name": "Alpha", "symbol": "ALP"},
        "quoteToken": {"address": "sol", "name": "Solana", "symbol": "SOL"},
        "priceUsd": "0.01",
        "marketCap": 100000,
        "liquidity": {"usd": 12000},
        "volume": {"m5": 500, "h1": 5000, "h24": 20000},
        "txns": {
            "m5": {"buys": 20, "sells": 5},
            "h1": {"buys": 100, "sells": 50},
        },
        "priceChange": {"h1": 12.5},
        "pairCreatedAt": 1760000000000,
        "url": "https://dexscreener.com/solana/example",
    }


def test_normalizes_solana_pair_and_computes_activity_score():
    row = normalize_pair(sample_pair(), "mintA")
    assert row is not None
    assert row["mint"] == "mintA"
    assert row["symbol"] == "ALP"
    assert row["volume_1h"] == 5000
    assert row["buys_5m"] == 20
    assert row["score"] == organic_score(sample_pair())


def test_rejects_non_solana_pair():
    pair = sample_pair()
    pair["chainId"] = "ethereum"
    assert normalize_pair(pair, "mintA") is None


def test_score_ignores_paid_promotion_fields():
    pair = sample_pair()
    baseline = organic_score(pair)
    pair["boosts"] = {"active": 100000}
    pair["paidPromotion"] = True
    pair["orders"] = [{"type": "tokenAd", "status": "approved"}]
    assert organic_score(pair) == baseline


def test_score_increases_with_real_market_activity():
    pair = sample_pair()
    baseline = organic_score(pair)
    pair["volume"]["h1"] = 50000
    assert organic_score(pair) > baseline


def test_score_rewards_transaction_count_not_just_buy_ratio():
    pair = sample_pair()
    baseline = organic_score(pair)
    pair["txns"]["m5"] = {"buys": 200, "sells": 50}
    assert organic_score(pair) > baseline


def test_organic_score_ignores_any_buyer_or_promotion_metadata():
    pair = sample_pair()
    baseline = organic_score(pair)
    pair["uniqueBuyers"] = 100000
    pair["topBuyerShare"] = 1.0
    pair["paidPromotion"] = True
    assert organic_score(pair) == baseline



def test_gecko_terminal_extracts_sol_tokens_and_excludes_quote_assets():
    payload = {
        "data": [
            {
                "relationships": {
                    "base_token": {"data": {"id": "solana_tokenA", "type": "token"}},
                    "quote_token": {"data": {"id": "solana_sol", "type": "token"}},
                }
            },
            {
                "relationships": {
                    "base_token": {"data": {"id": "solana_tokenB", "type": "token"}},
                    "quote_token": {"data": {"id": "solana_usdc", "type": "token"}},
                }
            },
        ],
        "included": [
            {"id": "solana_tokenA", "type": "token", "attributes": {"address": "tokenA", "symbol": "AAA"}},
            {"id": "solana_sol", "type": "token", "attributes": {"address": "So11111111111111111111111111111111111111112", "symbol": "SOL"}},
            {"id": "solana_tokenB", "type": "token", "attributes": {"address": "tokenB", "symbol": "BBB"}},
            {"id": "solana_usdc", "type": "token", "attributes": {"address": "usdcMint", "symbol": "USDC"}},
        ],
    }
    assert _gecko_pool_mints(payload) == ["tokenA", "tokenB"]
