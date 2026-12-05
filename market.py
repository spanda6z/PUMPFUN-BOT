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

    # The API returns pools where the mint may be either side of the pair.
    # Never display the quote token's name/symbol as if it were the requested mint.
    matching = []
    for pair in pairs:
        base = pair.get("baseToken") or {}
        quote = pair.get("quoteToken") or {}
        if base.get("address") == mint or quote.get("address") == mint:
            matching.append(pair)
    if not matching:
        return None
    matching.sort(
        key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0),
        reverse=True,
    )
    pair = matching[0]
    base = pair.get("baseToken") or {}
    quote = pair.get("quoteToken") or {}
    is_base = base.get("address") == mint
    token = base if is_base else quote
    price_usd = pair.get("priceUsd")
    market_cap = pair.get("marketCap") or pair.get("fdv") if is_base else None
    if not is_base:
        try:
            price_native = float(pair.get("priceNative") or 0)
            base_price = float(price_usd or 0)
            price_usd = base_price / price_native if price_native > 0 else None
        except (TypeError, ValueError, ZeroDivisionError):
            price_usd = None
    return {
        "mint": mint,
        "name": token.get("name") or "Unknown",
        "symbol": token.get("symbol") or "TOKEN",
        "price_usd": price_usd,
        "liquidity_usd": (pair.get("liquidity") or {}).get("usd"),
        "market_cap_usd": market_cap,
        "volume_24h": (pair.get("volume") or {}).get("h24"),
        "price_change_1h": (pair.get("priceChange") or {}).get("h1"),
        "url": pair.get("url"),
        "dex_id": pair.get("dexId"),
        "quote_symbol": (quote if is_base else base).get("symbol"),
    }
