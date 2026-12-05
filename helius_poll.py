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
RPC_URL = "https://mainnet.helius-rpc.com/"
PARSE_URL = "https://api-mainnet.helius-rpc.com/v0/transactions/"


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


async def _save_cursors(pool: asyncpg.Pool, cursors: dict[str, str]) -> None:
    async with pool.acquire() as conn:
        async with conn.transaction():
            for mint, signature in cursors.items():
                await conn.execute(
                    """INSERT INTO helius_poll_cursors(mint,last_signature,updated_at)
                       VALUES($1,$2,NOW())
                       ON CONFLICT(mint) DO UPDATE
                         SET last_signature=EXCLUDED.last_signature,updated_at=NOW()""",
                    mint, signature,
                )


async def poll_helius_once(pool: asyncpg.Pool, client: httpx.AsyncClient) -> int:
    """Fetch cheap signature lists, then parse all new signatures in one batch."""
    api_key = os.getenv("HELIUS_API_KEY", "").strip()
    if not api_key:
        # APScheduler reports a returned job as "executed successfully" even
        # though no RPC work happened. Emit an explicit operational error.
        log.error(
            "HELIUS_API_KEY is missing; buy monitoring is DISABLED. "
            "Set it in Railway Variables before expecting buy alerts."
        )
        return 0

    import webhook
    webhook._pool = pool
    webhook._http = client

    pending: dict[str, str] = {}
    signatures: list[str] = []
    for mint in await _active_mints(pool):
        response = await client.post(
            RPC_URL,
            params={"api-key": api_key},
            json={
                "jsonrpc": "2.0", "id": "pumpfun-bot",
                "method": "getSignaturesForAddress",
                "params": [mint, {"limit": 100, "commitment": "confirmed"}],
            },
        )
        response.raise_for_status()
        body: Any = response.json()
        if body.get("error"):
            raise RuntimeError(f"Helius signature lookup failed: {body['error']}")
        rows = body.get("result") or []
        if not rows:
            continue
        latest = str(rows[0]["signature"])
        previous = await _cursor(pool, mint)
        if previous is None:
            # Start from now; never flood the group with historical buys.
            await _save_cursors(pool, {mint: latest})
            log.info("Initialized Helius polling cursor for tracked mint %s", mint)
            continue
        found_cursor = False
        for row in rows:
            signature = str(row.get("signature") or "")
            if not signature:
                continue
            if signature == previous:
                found_cursor = True
                break
            if row.get("err") is None:
                signatures.append(signature)
        if not found_cursor and len(rows) == 100:
            log.warning(
                "Helius signature page filled for %s; processing newest 100 only",
                mint,
            )
        pending[mint] = latest

    unique = list(dict.fromkeys(signatures))
    if unique:
        # Enhanced parse endpoint accepts a batch of signatures. Chunk to its
        # documented request limit and process before advancing any cursors.
        for offset in range(0, len(unique), 100):
            batch = unique[offset:offset + 100]
            response = await client.post(
                PARSE_URL, params={"api-key": api_key},
                json={"transactions": batch},
            )
            response.raise_for_status()
            parsed: Any = response.json()
            if not isinstance(parsed, list):
                raise RuntimeError("Helius transaction parser returned an unexpected response")
            for tx in parsed:
                if isinstance(tx, dict):
                    await webhook.process_transaction(tx)

    if pending:
        await _save_cursors(pool, pending)
    return len(unique)


async def poll_helius_job(context: Any) -> None:
    pool = context.application.bot_data.get("db")
    client = context.application.bot_data.get("payment_http")
    if pool is None or client is None:
        return
    try:
        count = await poll_helius_once(pool, client)
        if count:
            log.info("Helius polling parsed %d new transaction(s)", count)
    except Exception:
        log.exception("Helius API polling cycle failed")
