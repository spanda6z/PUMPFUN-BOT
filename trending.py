"""Organic Pump.fun leaderboard collector.

Candidate discovery uses Pump.fun's public frontend routes (undocumented and
subject to change); DexScreener supplies pool market data. Paid boosts/profiles
are deliberately not read and never enter the score.
"""
from __future__ import annotations

import logging
import math
import os
import time
from datetime import datetime, timezone
from typing import Any

import asyncpg
import httpx

log = logging.getLogger(__name__)
PUMP_API = "https://frontend-api-v3.pump.fun"
DEX_API = "https://api.dexscreener.com"
DEFAULT_LIMIT = 100


def _number(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def organic_score(pair: dict[str, Any]) -> float:
    """Score only observed market activity; no boosts, ads, paid orders or promo fields."""
    volume = pair.get("volume") or {}
    txns = pair.get("txns") or {}
    buys_5m = _number((txns.get("m5") or {}).get("buys"))
    sells_5m = _number((txns.get("m5") or {}).get("sells"))
    buys_1h = _number((txns.get("h1") or {}).get("buys"))
    sells_1h = _number((txns.get("h1") or {}).get("sells"))
    vol5 = _number(volume.get("m5"))
    vol1 = _number(volume.get("h1"))
    vol24 = _number(volume.get("h24"))
    liquidity = _number((pair.get("liquidity") or {}).get("usd"))
    # Diminishing returns limit the effect of extreme raw volume.
    activity = 8 * math.log1p(vol5) + 5 * math.log1p(vol1) + 2 * math.log1p(vol24)
    buy_ratio_5m = buys_5m / max(1.0, buys_5m + sells_5m)
    buy_ratio_1h = buys_1h / max(1.0, buys_1h + sells_1h)
    # Reward actual transaction count as well as buy-side balance. A ratio
    # alone can make a token with one trade look deceptively strong.
    count_quality = 3 * math.log1p(buys_5m + sells_5m) + 2 * math.log1p(buys_1h + sells_1h)
    flow = 12 * buy_ratio_5m + 8 * buy_ratio_1h
    liquidity_quality = 5 * math.log1p(liquidity)
    return round(activity + count_quality + flow + liquidity_quality, 4)


def normalize_pair(pair: dict[str, Any], mint: str) -> dict[str, Any] | None:
    if pair.get("chainId") != "solana":
        return None
    base = pair.get("baseToken") or {}
    quote = pair.get("quoteToken") or {}
    if base.get("address") != mint and quote.get("address") != mint:
        return None
    # Prefer the actual candidate token, whether it is base or quote.
    token = base if base.get("address") == mint else quote
    created = pair.get("pairCreatedAt")
    age_minutes = None
    if created:
        age_minutes = max(0.0, (time.time() * 1000 - _number(created)) / 60000)
    volume = pair.get("volume") or {}
    txns = pair.get("txns") or {}
    m5 = txns.get("m5") or {}
    return {
        "mint": mint,
        "name": token.get("name") or "Unknown",
        "symbol": token.get("symbol") or "TOKEN",
        "price_usd": _number(pair.get("priceUsd")),
        "market_cap_usd": _number(pair.get("marketCap") or pair.get("fdv")),
        "liquidity_usd": _number((pair.get("liquidity") or {}).get("usd")),
        "volume_5m": _number(volume.get("m5")),
        "volume_1h": _number(volume.get("h1")),
        "volume_24h": _number(volume.get("h24")),
        "price_change_1h": _number((pair.get("priceChange") or {}).get("h1")),
        "buys_5m": int(_number(m5.get("buys"))),
        "sells_5m": int(_number(m5.get("sells"))),
        "pair_created_at": datetime.fromtimestamp(_number(created) / 1000, timezone.utc) if created else None,
        "url": pair.get("url"),
        "score": organic_score(pair),
        "age_minutes": age_minutes,
    }


async def discover_pump_mints(client: httpx.AsyncClient, limit: int = DEFAULT_LIMIT) -> list[str]:
    """Read newest Pump.fun coins. These frontend routes are unofficial and may change."""
    # The old /coins/latest route has started returning 404. Prefer the
    # collection route, then retain older routes as fallbacks.
    endpoints = [
        (f"{PUMP_API}/coins", {
            "limit": min(limit, 100), "offset": 0,
            "sort": "created_timestamp", "order": "DESC",
            "includeNsfw": "false",
        }),
        (f"{PUMP_API}/coins/latest", {"limit": min(limit, 100), "offset": 0}),
        (f"{PUMP_API}/coins/king-of-the-hill", {
            "includeNsfw": "false", "limit": min(limit, 100), "offset": 0,
        }),
    ]
    found: list[str] = []
    seen: set[str] = set()
    for url, params in endpoints:
        try:
            response = await client.get(url, params=params)
            if response.status_code == 404:
                continue
            response.raise_for_status()
            payload = response.json()
            rows = payload if isinstance(payload, list) else payload.get("coins", payload.get("data", []))
            if isinstance(rows, dict):
                rows = [rows]
            for row in rows if isinstance(rows, list) else []:
                mint = row.get("mint") or row.get("address")
                if mint and mint not in seen:
                    seen.add(mint)
                    found.append(str(mint))
                    if len(found) >= limit:
                        return found
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            log.warning("Pump.fun candidate endpoint unavailable (%s): %s", url, exc)
    return found


def _gecko_pool_mints(payload: dict[str, Any], limit: int = DEFAULT_LIMIT) -> list[str]:
    """Extract non-quote Solana token mints from GeckoTerminal's new-pools response."""
    included = {
        item.get("id"): item.get("attributes") or {}
        for item in payload.get("included", [])
        if item.get("type") == "token"
    }
    quote_symbols = {"SOL", "WSOL", "USDC", "USDT", "USDS"}
    quote_mints = {"So11111111111111111111111111111111111111112"}
    found: list[str] = []
    seen: set[str] = set()
    for pool in payload.get("data", []):
        relationships = pool.get("relationships") or {}
        for side in ("base_token", "quote_token"):
            token_ref = (relationships.get(side) or {}).get("data") or {}
            token = included.get(token_ref.get("id"), {})
            mint = token.get("address")
            symbol = str(token.get("symbol") or "").upper()
            if not mint and token_ref.get("id", "").startswith("solana_"):
                mint = token_ref["id"][len("solana_"):]
            if not mint or mint in quote_mints or symbol in quote_symbols:
                continue
            if mint not in seen:
                seen.add(mint)
                found.append(str(mint))
                if len(found) >= limit:
                    return found
    return found


async def discover_gecko_mints(client: httpx.AsyncClient, limit: int = DEFAULT_LIMIT) -> list[str]:
    """Fallback discovery from GeckoTerminal's keyless Solana new-pools feed."""
    url = "https://api.geckoterminal.com/api/v2/networks/solana/new_pools"
    try:
        response = await client.get(url, params={"page": 1, "include": "base_token,quote_token,dex"})
        response.raise_for_status()
        mints = _gecko_pool_mints(response.json(), limit)
        log.info("GeckoTerminal supplied %d Solana pool token candidates", len(mints))
        return mints
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        log.warning("GeckoTerminal candidate fallback unavailable: %s", exc)
        return []


async def collect_organic_trending(pool: asyncpg.Pool, limit: int = DEFAULT_LIMIT) -> int:
    """Fetch candidates, enrich them in DexScreener batches, and upsert organic snapshots."""
    timeout = httpx.Timeout(15.0, connect=5.0)
    async with httpx.AsyncClient(timeout=timeout, headers={"User-Agent": "PumpfunBot/1.0"}) as client:
        mints = await discover_pump_mints(client, limit)
        if not mints:
            log.warning("Pump.fun candidate endpoints returned no mints; trying GeckoTerminal")
            mints = await discover_gecko_mints(client, limit)
        if not mints:
            log.warning("No trending candidates discovered from Pump.fun or GeckoTerminal")
            return 0
        pairs: list[dict[str, Any]] = []
        for offset in range(0, len(mints), 30):
            batch = mints[offset:offset + 30]
            response = await client.get(
                f"{DEX_API}/tokens/v1/solana/{','.join(batch)}"
            )
            response.raise_for_status()
            data = response.json()
            if isinstance(data, list):
                pairs.extend(data)

    best: dict[str, dict[str, Any]] = {}
    for pair in pairs:
        base = (pair.get("baseToken") or {}).get("address")
        quote = (pair.get("quoteToken") or {}).get("address")
        mint = base if base in mints else quote if quote in mints else None
        if not mint:
            continue
        row = normalize_pair(pair, mint)
        if not row:
            continue
        existing = best.get(mint)
        if existing is None or row["liquidity_usd"] > existing["liquidity_usd"]:
            best[mint] = row

    min_liquidity = _number(os.getenv("MIN_TRENDING_LIQUIDITY_USD", "5000"), 5000)
    min_age = _number(os.getenv("MIN_COIN_AGE_MINUTES", "5"), 5)
    max_age = _number(os.getenv("MAX_COIN_AGE_MINUTES", "10080"), 10080)
    accepted = [
        row for row in best.values()
        if row["liquidity_usd"] >= min_liquidity
        and row["age_minutes"] is not None
        and min_age <= row["age_minutes"] <= max_age
        and row["volume_5m"] + row["volume_1h"] + row["volume_24h"] > 0
    ]
    if not accepted:
        return 0

    async with pool.acquire() as conn:
        async with conn.transaction():
            # Serialize concurrent timer/manual refresh writes across bot instances.
            acquired = await conn.fetchval("SELECT pg_try_advisory_xact_lock(72419031)")
            if not acquired:
                return 0
            banned_rows = await conn.fetch(
                "SELECT mint FROM token_bans WHERE mint = ANY($1::text[])",
                [row["mint"] for row in accepted],
            )
            banned = {str(item["mint"]) for item in banned_rows}
            accepted = [row for row in accepted if row["mint"] not in banned]
            if not accepted:
                return 0
            for row in accepted:
                values = (
                    row["mint"], row["symbol"], row["name"], row["price_usd"],
                    row["market_cap_usd"], row["liquidity_usd"], row["volume_5m"],
                    row["volume_1h"], row["volume_24h"], row["price_change_1h"],
                    row["buys_5m"], row["sells_5m"], row["pair_created_at"], row["score"],
                )
                await conn.execute(
                    """INSERT INTO trending_snapshots
                       (mint,symbol,name,price_usd,market_cap_usd,liquidity_usd,
                        volume_5m,volume_1h,volume_24h,price_change_1h,
                        buys_5m,sells_5m,pair_created_at,score,dex_url,updated_at)
                       VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,NOW())
                       ON CONFLICT(mint) DO UPDATE SET
                        symbol=EXCLUDED.symbol,name=EXCLUDED.name,
                        price_usd=EXCLUDED.price_usd,market_cap_usd=EXCLUDED.market_cap_usd,
                        liquidity_usd=EXCLUDED.liquidity_usd,volume_5m=EXCLUDED.volume_5m,
                        volume_1h=EXCLUDED.volume_1h,volume_24h=EXCLUDED.volume_24h,
                        price_change_1h=EXCLUDED.price_change_1h,
                        buys_5m=EXCLUDED.buys_5m,sells_5m=EXCLUDED.sells_5m,
                        pair_created_at=EXCLUDED.pair_created_at,
                        score=EXCLUDED.score,dex_url=EXCLUDED.dex_url,updated_at=NOW()""",
                    *values, row["url"],
                )
                await conn.execute(
                    """INSERT INTO trending_history
                       (mint,symbol,name,price_usd,market_cap_usd,liquidity_usd,
                        volume_5m,volume_1h,volume_24h,buys_5m,sells_5m,score)
                       VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)""",
                    row["mint"], row["symbol"], row["name"], row["price_usd"],
                    row["market_cap_usd"], row["liquidity_usd"], row["volume_5m"],
                    row["volume_1h"], row["volume_24h"], row["buys_5m"],
                    row["sells_5m"], row["score"],
                )
            # Keep bounded history; the leaderboard currently needs short-term context.
            await conn.execute(
                "DELETE FROM trending_history WHERE snapshot_at < NOW() - INTERVAL '14 days'"
            )
            # Buyer observations support short-term concentration signals;
            # retaining them indefinitely would grow the event table without value.
            await conn.execute(
                "DELETE FROM trending_trade_events WHERE observed_at < NOW() - INTERVAL '14 days'"
            )
            await conn.execute(
                "DELETE FROM alert_rate_events WHERE created_at < NOW() - INTERVAL '2 days'"
            )
    return len(accepted)


async def get_organic_leaderboard(pool: asyncpg.Pool, limit: int = 10) -> list[asyncpg.Record]:
    return await pool.fetch(
        """WITH buyer_stats AS (
               SELECT mint, SUM(wallet_count) AS observed_buys_5m,
                      COUNT(*) AS unique_buyers_5m,
                      MAX(wallet_count)::DOUBLE PRECISION
                        / NULLIF(SUM(wallet_count), 0) AS top_buyer_share_5m
               FROM (
                   SELECT mint,buyer,COUNT(*) AS wallet_count
                   FROM trending_trade_events
                   WHERE observed_at > NOW() - INTERVAL '5 minutes'
                   GROUP BY mint,buyer
               ) wallet_counts
               GROUP BY mint
           )
           SELECT s.mint,s.name,s.symbol,s.price_usd,s.market_cap_usd,s.liquidity_usd,
                  s.volume_5m,s.volume_1h,s.volume_24h,s.buys_5m,s.sells_5m,
                  s.score,s.dex_url,s.updated_at,
                  COALESCE(b.observed_buys_5m,0) AS observed_buys_5m,
                  COALESCE(b.unique_buyers_5m,0) AS unique_buyers_5m,
                  COALESCE(b.top_buyer_share_5m,0) AS top_buyer_share_5m,
                  (s.score
                    + LEAST(10.0, 2.0 * LN(1.0 + COALESCE(b.unique_buyers_5m,0)))
                    - LEAST(12.0, 20.0 * GREATEST(0.0, COALESCE(b.top_buyer_share_5m,0)-0.25))
                  ) AS adjusted_score
           FROM trending_snapshots s
           LEFT JOIN buyer_stats b ON b.mint=s.mint
           WHERE s.updated_at > NOW() - INTERVAL '15 minutes'
           ORDER BY adjusted_score DESC, s.volume_1h DESC
           LIMIT $1""",
        max(1, min(limit, 25)),
    )
