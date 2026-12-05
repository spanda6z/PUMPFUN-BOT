"""Helius webhook subscription synchronization."""
from __future__ import annotations

import logging
import os
from typing import Any

import asyncpg
import httpx

log = logging.getLogger(__name__)
API_BASE = "https://api-mainnet.helius-rpc.com/v0/webhooks"


def _raise_helius_error(response: httpx.Response, operation: str) -> None:
    """Raise with Helius' validation message, never logging request headers/secrets."""
    if response.is_error:
        detail = response.text[:2000].replace("\\n", " ")
        log.error("Helius %s failed: HTTP %s; response=%s",
                  operation, response.status_code, detail)
        raise RuntimeError(
            f"Helius {operation} failed with HTTP {response.status_code}: {detail}"
        )


class HeliusConfigError(RuntimeError):
    pass


async def _tracked_mints(pool: asyncpg.Pool) -> list[str]:
    rows = await pool.fetch(
        "SELECT DISTINCT tracked_mint FROM groups "
        "WHERE is_active=TRUE AND tracked_mint IS NOT NULL ORDER BY tracked_mint"
    )
    mints = {str(row["tracked_mint"]) for row in rows}
    # Subscribe to the currently fresh organic candidate set so enhanced
    # transaction events can provide observed buyer-wallet metrics.
    try:
        limit = max(0, min(int(os.getenv("TRENDING_WEBHOOK_MINT_LIMIT", "100")), 500))
    except ValueError:
        limit = 100
    if limit:
        candidates = await pool.fetch(
            """SELECT mint FROM trending_snapshots
               WHERE updated_at > NOW() - INTERVAL '15 minutes'
               ORDER BY score DESC LIMIT $1""", limit
        )
        mints.update(str(row["mint"]) for row in candidates)
    return sorted(mints)


async def _stored_webhook_id(pool: asyncpg.Pool) -> str | None:
    return await pool.fetchval("SELECT value FROM app_settings WHERE key='helius_webhook_id'")


async def _store_webhook_id(pool: asyncpg.Pool, webhook_id: str) -> None:
    await pool.execute(
        """INSERT INTO app_settings(key,value) VALUES('helius_webhook_id',$1)
           ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()""",
        webhook_id,
    )


async def _clear_webhook_id(pool: asyncpg.Pool) -> None:
    await pool.execute("DELETE FROM app_settings WHERE key='helius_webhook_id'")


async def sync_helius_webhook(pool: asyncpg.Pool) -> str:
    """Create or update the shared enhanced webhook for all active tracked mints."""
    api_key = os.getenv("HELIUS_API_KEY", "").strip()
    endpoint = os.getenv("HELIUS_WEBHOOK_URL", "").strip()
    secret = os.getenv("HELIUS_WEBHOOK_SECRET", "").strip()
    if not api_key or not endpoint or not secret:
        raise HeliusConfigError(
            "Set HELIUS_API_KEY, HELIUS_WEBHOOK_URL and HELIUS_WEBHOOK_SECRET "
            "to enable automatic subscription management"
        )

    mints = await _tracked_mints(pool)
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(20.0, connect=5.0), headers=headers
    ) as client:
        webhook_id = await _stored_webhook_id(pool)
        if not mints:
            if webhook_id:
                response = await client.delete(f"{API_BASE}/{webhook_id}")
                if response.status_code not in (200, 204, 404):
                    _raise_helius_error(response, "webhook API request")
                await _clear_webhook_id(pool)
                log.info("Removed empty Helius webhook subscription %s", webhook_id)
            return "no_active_mints"
        if not webhook_id:
            response = await client.post(API_BASE, json={
                "webhookURL": endpoint,
                "transactionTypes": ["SWAP", "BUY", "SELL"],
                "accountAddresses": mints,
                "webhookType": "enhanced",
                "authHeader": f"Bearer {secret}",
            })
            _raise_helius_error(response, "webhook API request")
            data = response.json()
            webhook_id = data.get("webhookID") or data.get("webhookId")
            if not webhook_id:
                raise RuntimeError("Helius create response did not include webhookID")
            await _store_webhook_id(pool, str(webhook_id))
            log.info("Created Helius webhook %s for %d mints", webhook_id, len(mints))
            return str(webhook_id)

        response = await client.get(f"{API_BASE}/{webhook_id}")
        _raise_helius_error(response, "webhook API request")
        current: dict[str, Any] = response.json()
        body = {
            "webhookURL": endpoint,
            "transactionTypes": current.get("transactionTypes") or ["SWAP", "BUY", "SELL"],
            "accountAddresses": mints,
            "webhookType": current.get("webhookType") or "enhanced",
            "authHeader": f"Bearer {secret}",
        }
        for field in ("txnStatus", "encoding"):
            if field in current:
                body[field] = current[field]
        update = await client.put(f"{API_BASE}/{webhook_id}", json=body)
        _raise_helius_error(update, "webhook update")
        log.info("Synchronized Helius webhook %s with %d mints", webhook_id, len(mints))
        return str(webhook_id)
