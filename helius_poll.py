"""API-key-only Helius polling for tracked-token buy alerts.

Avoids requiring a separately hosted webhook receiver. The existing buy
classifier and delivery outbox are reused for identical group alert behavior.
"""
from __future__ import annotations

import logging
import os
from typing import Any
from urllib.parse import quote

import asyncpg
import httpx

log = logging.getLogger(__name__)
HISTORY_BASE = "https://api-mainnet.helius-rpc.com/v0/addresses"


async def _active_mints(pool: asyncpg.Pool) -> list[str]:
    rows = await pool.fetch(
        """SELECT DISTINCT tracked_mint FROM groups
           WHERE is_active=TRUE AND tracked_mint IS NOT NULL
           ORDER BY tracked_mint"""
    )
    return [str(row["tracked_mint"]) for row in rows]


async def _cursor(pool: asyncpg.Pool, mint: str) -> str | None:
    return await pool.fetchval(
        "SELECT last_signature FROM helius_poll_cursors WHERE mint=$1", mint
    )


async def _save_cursor(pool: asyncpg.Pool, mint: str, signature: str) -> None:
    await pool.execute(
        """INSERT INTO helius_poll_cursors(mint,last_signature,updated_at)
           VALUES($1,$2,NOW())
           ON CONFLICT(mint) DO UPDATE
             SET last_signature=EXCLUDED.last_signature,updated_at=NOW()""",
        mint, signature,
    )


async def poll_helius_once(pool: asyncpg.Pool, client: httpx.AsyncClient) -> int:
    """Poll recent SWAP transactions for active tracked mints."""
    api_key = os.getenv("HELIUS_API_KEY", "").strip()
    if not api_key:
        return 0

    import webhook
    webhook._pool = pool
    webhook._http = client

    sent = 0
    for mint in await _active_mints(pool):
        params = {"api-key": api_key, "limit": "100", "type": "SWAP",
                  "sort-order": "desc"}
        url = f"{HISTORY_BASE}/{quote(mint, safe='')}/transactions"
        response = await client.get(url, params=params)
        response.raise_for_status()
        data: Any = response.json()
        if not isinstance(data, list) or not data:
            continue
        transactions = [
            item for item in data
            if isinstance(item, dict) and item.get("signature")
        ]
        if not transactions:
            continue

        previous = await _cursor(pool, mint)
        signatures = [str(item["signature"]) for item in transactions]
        if previous is None:
            await _save_cursor(pool, mint, signatures[0])
            log.info("Initialized Helius polling cursor for tracked mint %s", mint)
            continue

        fresh = []
        for tx in transactions:
            if str(tx["signature"]) == previous:
                break
            fresh.append(tx)
        if not fresh:
            continue

        for tx in reversed(fresh):
            sent += await webhook.process_transaction(tx)
        await _save_cursor(pool, mint, signatures[0])
        if len(fresh) == len(transactions):
            log.warning(
                "Helius polling page filled for %s; older events may need a backfill",
                mint,
            )
    return sent


async def poll_helius_job(context: Any) -> None:
    pool = context.application.bot_data.get("db")
    client = context.application.bot_data.get("payment_http")
    if pool is None or client is None:
        return
    try:
        sent = await poll_helius_once(pool, client)
        if sent:
            log.info("Helius polling delivered %d buy alert(s)", sent)
    except Exception:
        log.exception("Helius API polling cycle failed")
