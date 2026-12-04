"""Public token metadata lookup via DexScreener's Solana token-pairs endpoint."""
from __future__ import annotations

import httpx

BASE = "https://api.dexscreener.com/token-pairs/v1/solana"


async def lookup_token(mint: str) -> dict | None:
    timeout = httpx.Timeout(10.0, connect=5.0)
    async with httpx.AsyncClient(timeout=timeout, headers={"User-Agent": "PumpfunBot/1.0"}) as client:
        response = await client.get(f"{BASE}/{mint}")
        response.raise_for_status()
        pairs = response.json()
    if not isinstance(pairs, list) or not pairs:
        return None
    pairs.sort(key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0), reverse=True)
    pair = pairs[0]
    base = pair.get("baseToken") or {}
    quote = pair.get("quoteToken") or {}
    return {
        "mint": base.get("address") or mint,
        "name": base.get("name") or "Unknown",
        "symbol": base.get("symbol") or "TOKEN",
        "price_usd": pair.get("priceUsd"),
        "liquidity_usd": (pair.get("liquidity") or {}).get("usd"),
        "market_cap_usd": pair.get("marketCap") or pair.get("fdv"),
        "url": pair.get("url"),
        "dex_id": pair.get("dexId"),
        "quote_symbol": quote.get("symbol"),
    }
