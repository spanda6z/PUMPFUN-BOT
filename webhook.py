"""Helius enhanced-transaction webhook receiver.

Run as a separate Railway service: uvicorn webhook:app --host 0.0.0.0 --port $PORT
"""
from __future__ import annotations

import hmac
from contextlib import asynccontextmanager
from html import escape
import logging
from dotenv import load_dotenv
import os
from decimal import Decimal
from typing import Any

import asyncpg
import httpx
from fastapi import FastAPI, Header, HTTPException, Request

from db import create_pool, migrate

load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("pumpfun_webhook")

_pool: asyncpg.Pool | None = None
_http: httpx.AsyncClient | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _pool, _http
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL is required")
    _pool = await create_pool(database_url)
    await migrate(_pool)
    _http = httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=5.0))
    try:
        yield
    finally:
        if _http:
            await _http.aclose()
            _http = None
        if _pool:
            await _pool.close()
            _pool = None


app = FastAPI(
    title="Pumpfun Bot Helius receiver", docs_url=None, redoc_url=None,
    lifespan=lifespan,
)


def _authorized(value: str | None) -> bool:
    secret = os.getenv("HELIUS_WEBHOOK_SECRET", "")
    if not secret or not value:
        return False
    supplied = value.removeprefix("Bearer ").strip()
    expected = secret.removeprefix("Bearer ").strip()
    return hmac.compare_digest(supplied, expected)


def _buy_details(tx: dict[str, Any], mint: str) -> dict[str, Any] | None:
    if tx.get("transactionError") is not None:
        return None
    tx_type = str(tx.get("type") or "").upper()
    if tx_type not in {"SWAP", "BUY", "TOKEN_BUY"}:
        return None

    transfers = tx.get("tokenTransfers") or []
    received = [
        item for item in transfers
        if item.get("mint") == mint and item.get("toUserAccount")
    ]
    if not received:
        return None

    # The recipient of the acquired token is the buyer. Prefer its native
    # balance delta; Helius reports lamport deltas in accountData.
    buyer = received[0]["toUserAccount"]
    account_rows = tx.get("accountData") or []
    balance_row = next(
        (row for row in account_rows if row.get("account") == buyer
         or row.get("userAccount") == buyer),
        None,
    )
    lamports_out = 0
    if balance_row:
        delta = int(balance_row.get("nativeBalanceChange") or 0)
        fee = int(tx.get("fee") or 0) if buyer == tx.get("feePayer") else 0
        lamports_out = max(0, -delta - fee)

    # Do not infer trade spend from generic nativeTransfers: rent, tips,
    # and unrelated SOL transfers can otherwise be misreported as a buy.
    token_amount = sum(
        Decimal(str(item.get("tokenAmount") or 0)) for item in received
    )
    sol_amount = Decimal(lamports_out) / Decimal(1_000_000_000)
    if sol_amount <= 0 or token_amount <= 0:
        return None
    return {"buyer": buyer, "sol_amount": sol_amount, "token_amount": token_amount}


def _format_amount(value: Decimal) -> str:
    return f"{value:,.4f}".rstrip("0").rstrip(".")


async def _allow_group_alert(pool: asyncpg.Pool, signature: str,
                            chat_id: int, limit_per_minute: int) -> bool:
    """Serialize group alert admission so concurrent webhook batches respect the cap."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", chat_id)
            already_counted = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM alert_rate_events WHERE signature=$1 AND chat_id=$2)",
                signature, chat_id,
            )
            if already_counted:
                return True  # Helius retry for an already-admitted alert.
            recent = await conn.fetchval(
                """SELECT COUNT(*) FROM alert_rate_events
                   WHERE chat_id=$1 AND created_at > NOW() - INTERVAL '1 minute'""",
                chat_id,
            )
            if recent >= max(0, limit_per_minute):
                return False
            await conn.execute(
                """INSERT INTO alert_rate_events(signature,chat_id)
                   VALUES($1,$2) ON CONFLICT(signature,chat_id) DO NOTHING""",
                signature, chat_id,
            )
            return True


async def _send_buy_alert(chat_id: int, tx: dict[str, Any], mint: str,
                          details: dict[str, Any], title: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    if not token or _http is None:
        raise RuntimeError("Telegram token or HTTP client missing; cannot send buy alert")
    buyer = details["buyer"]
    signature = tx.get("signature", "")
    text = (
        f"🟢 <b>{escape(str(title))}</b> buy detected\n\n"
        f"💰 <b>{_format_amount(details['sol_amount'])} SOL</b> spent\n"
        f"🪙 {_format_amount(details['token_amount'])} tokens\n"
        f"👤 <code>{escape(str(buyer[:5] + '…' + buyer[-5:]))}</code>\n"
        f"🔎 <a href=\"https://solscan.io/tx/{escape(str(signature), quote=True)}\">View transaction</a>\n"
        f"CA: <code>{escape(str(mint))}</code>"
    )
    response = await _http.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": text, "parse_mode": "HTML",
              "disable_web_page_preview": True},
    )
    response.raise_for_status()


async def process_transaction(tx: dict[str, Any]) -> int:
    if _pool is None:
        raise RuntimeError("Database pool is not ready")
    signature = tx.get("signature")
    if not signature:
        return 0

    # A transaction may contain multiple token mints. Check each mint that
    # appears as a received token transfer, then match configured groups.
    mints = {
        str(item.get("mint")) for item in (tx.get("tokenTransfers") or [])
        if item.get("mint") and item.get("toUserAccount")
    }
    alerts = 0
    delivery_failures = 0
    for mint in mints:
        details = _buy_details(tx, mint)
        if not details:
            continue

        # Capture observed buyers only for mints currently in the organic
        # candidate set. These are enhanced-webhook observations, not a claim
        # of complete chain-wide coverage.
        is_trending = await _pool.fetchval(
            """SELECT EXISTS(
                 SELECT 1 FROM trending_snapshots
                 WHERE mint=$1 AND updated_at > NOW() - INTERVAL '15 minutes'
               )""", mint
        )
        if is_trending:
            await _pool.execute(
                """INSERT INTO trending_trade_events
                   (signature,mint,buyer,sol_amount,token_amount)
                   VALUES($1,$2,$3,$4,$5)
                   ON CONFLICT(signature,mint) DO NOTHING""",
                signature, mint, details["buyer"], details["sol_amount"],
                details["token_amount"],
            )

        groups = await _pool.fetch(
            """SELECT chat_id,title,min_buy_sol,max_alerts_per_minute FROM groups
               WHERE is_active=TRUE AND tracked_mint=$1""", mint
        )
        if not groups:
            continue
        await _pool.execute(
            """INSERT INTO seen_transactions
               (signature,mint,buyer,sol_amount,token_amount)
               VALUES($1,$2,$3,$4,$5)
               ON CONFLICT(signature,mint) DO NOTHING""",
            signature, mint, details["buyer"], details["sol_amount"],
            details["token_amount"],
        )
        for group in groups:
            if details["sol_amount"] < Decimal(str(group["min_buy_sol"])):
                continue
            chat_id = group["chat_id"]
            admitted = await _allow_group_alert(
                _pool, signature, chat_id, int(group["max_alerts_per_minute"])
            )
            if not admitted:
                log.warning("Buy alert rate limit reached for group %s", chat_id)
                continue
            await _pool.execute(
                """INSERT INTO buy_alert_deliveries(signature,chat_id)
                   VALUES($1,$2) ON CONFLICT(signature,chat_id) DO NOTHING""",
                signature, chat_id,
            )
            claimed = await _pool.fetchval(
                """UPDATE buy_alert_deliveries
                   SET attempts=attempts+1,status='sending',last_error=NULL,
                       updated_at=NOW()
                   WHERE signature=$1 AND chat_id=$2 AND status <> 'sent'
                     AND (status <> 'sending' OR updated_at < NOW() - INTERVAL '2 minutes')
                   RETURNING TRUE""", signature, chat_id
            )
            if not claimed:
                continue
            try:
                await _send_buy_alert(
                    chat_id, tx, mint, details, group["title"] or "Token"
                )
                await _pool.execute(
                    """UPDATE buy_alert_deliveries
                       SET status='sent',sent_at=NOW(),last_error=NULL
                       WHERE signature=$1 AND chat_id=$2""", signature, chat_id
                )
                alerts += 1
            except Exception as exc:
                await _pool.execute(
                    """UPDATE buy_alert_deliveries
                       SET status='failed',last_error=$3
                       WHERE signature=$1 AND chat_id=$2""",
                    signature, chat_id, str(exc)[:1000],
                )
                delivery_failures += 1
                log.exception("Could not deliver buy alert to chat %s", chat_id)
    if delivery_failures:
        # Return a 5xx to Helius so it redelivers the event. Already-sent
        # destinations remain protected by the outbox's idempotency claim.
        raise RuntimeError(f"{delivery_failures} buy alert delivery(ies) failed")
    return alerts


@app.get("/health")
async def health() -> dict[str, str]:
    if _pool is None:
        raise HTTPException(status_code=503, detail="Database pool is starting")
    try:
        await _pool.fetchval("SELECT 1")
    except Exception as exc:
        log.warning("Webhook health check failed: %s", exc)
        raise HTTPException(status_code=503, detail="Database unavailable") from exc
    return {"status": "ok"}


@app.post("/webhook/helius")
async def helius_webhook(
    request: Request,
    authorization: str | None = Header(default=None),
    x_helius_secret: str | None = Header(default=None),
) -> dict[str, int]:
    if not _authorized(authorization) and not _authorized(x_helius_secret):
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON") from exc
    if not isinstance(payload, list):
        raise HTTPException(status_code=400, detail="Expected Helius enhanced webhook array")
    count = 0
    try:
        for tx in payload:
            if isinstance(tx, dict):
                count += await process_transaction(tx)
    except Exception as exc:
        log.exception("Helius event batch was not fully processed")
        raise HTTPException(status_code=503, detail="Event processing failed; retry delivery") from exc
    return {"alerts_sent": count, "events_received": len(payload)}
