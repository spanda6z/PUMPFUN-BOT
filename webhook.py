"""Helius enhanced-transaction webhook receiver.

Run as a separate Railway service: uvicorn webhook:app --host 0.0.0.0 --port $PORT
"""
from __future__ import annotations

import asyncio
import hmac
import json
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
from market import lookup_token
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# Telegram Bot API tokens are embedded in URL paths; never let HTTPX log them.
for _logger_name in ("httpx", "httpcore"):
    logging.getLogger(_logger_name).setLevel(logging.WARNING)
log = logging.getLogger("pumpfun_webhook")

_pool: asyncpg.Pool | None = None
_http: httpx.AsyncClient | None = None
_worker_task: asyncio.Task | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _pool, _http, _worker_task
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL is required")
    _pool = await create_pool(database_url)
    await migrate(_pool)
    _http = httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=5.0))
    _worker_task = asyncio.create_task(_inbox_worker(), name="helius-inbox-worker")
    try:
        yield
    finally:
        if _worker_task:
            _worker_task.cancel()
            try:
                await _worker_task
            except asyncio.CancelledError:
                pass
            _worker_task = None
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

    # The recipient of the acquired token is the buyer. Helius' structured
    # swap event is the best source for the actual swap input; account balance
    # deltas are a fallback because they can also include rent/other movements.
    buyer = received[0]["toUserAccount"]
    lamports_out = 0
    amount_source = "unavailable"
    swap = ((tx.get("events") or {}).get("swap") or {})
    native_input = swap.get("nativeInput") or {}
    if isinstance(native_input, dict):
        input_account = native_input.get("account")
        input_amount = native_input.get("amount")
        if input_account in (None, buyer) and input_amount is not None:
            lamports_out = abs(int(input_amount))
            if lamports_out > 0:
                amount_source = "swap_event"

    if lamports_out <= 0:
        account_rows = tx.get("accountData") or []
        balance_row = next(
            (row for row in account_rows if row.get("account") == buyer
             or row.get("userAccount") == buyer),
            None,
        )
        if balance_row:
            delta = int(balance_row.get("nativeBalanceChange") or 0)
            fee = int(tx.get("fee") or 0) if buyer == tx.get("feePayer") else 0
            lamports_out = max(0, -delta - fee)
            if lamports_out > 0:
                amount_source = "wallet_balance_delta_estimate"

    # Do not infer trade spend from generic nativeTransfers: rent, tips,
    # and unrelated SOL transfers can otherwise be misreported as a buy.
    token_amount = sum(
        Decimal(str(item.get("tokenAmount") or 0)) for item in received
    )
    sol_amount = Decimal(lamports_out) / Decimal(1_000_000_000)
    if sol_amount <= 0 or token_amount <= 0:
        return None
    return {
        "buyer": buyer,
        "sol_amount": sol_amount,
        "token_amount": token_amount,
        "sol_amount_source": amount_source,
    }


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
    buyer = str(details["buyer"])
    signature = str(tx.get("signature", ""))
    market = None
    try:
        market = await lookup_token(mint)
    except Exception:
        log.warning("Market enrichment unavailable for mint %s", mint, exc_info=True)

    def money(value: Any) -> str:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return "N/A"
        if number >= 1_000_000:
            return f"${number / 1_000_000:.2f}M"
        if number >= 1_000:
            return f"${number / 1_000:.1f}K"
        return f"${number:,.2f}"

    def price(value: Any) -> str:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return "N/A"
        return f"${number:.8f}".rstrip("0").rstrip(".")

    symbol = str((market or {}).get("symbol") or "TOKEN").upper()
    token_name = str((market or {}).get("name") or symbol)
    price_usd = (market or {}).get("price_usd")
    market_cap = (market or {}).get("market_cap_usd")
    liquidity = (market or {}).get("liquidity_usd")
    change_1h = (market or {}).get("price_change_1h")
    volume_24h = (market or {}).get("volume_24h")
    token_amount = Decimal(str(details["token_amount"]))
    sol_amount = Decimal(str(details["sol_amount"]))
    est_usd = None
    if price_usd is not None:
        try:
            est_usd = float(token_amount) * float(price_usd)
        except (TypeError, ValueError):
            pass

    change_text = f" ({float(change_1h):+.1f}% 1h)" if change_1h is not None else ""
    holder_text = " · 🆕 New Holder" if details.get("new_holder") else ""
    activity = ""
    if details.get("buys_today") is not None:
        activity = (f"\\n🔥 Buys today: {int(details['buys_today'])} · "
                    f"Volume: {_format_amount(Decimal(str(details['volume_today_sol'])))} SOL")
    usd_text = f" (~{money(est_usd)})" if est_usd is not None else ""
    # Keep the full token name prominent; the ticker is supplementary.
    # All market fields remain explicitly unavailable when enrichment is missing.
    lines = [
        f"🥇 | <b>{escape(token_name)}</b> · <code>{escape(symbol)}</code>",
        "",
        f"🚨 <b>{escape(token_name)} BUY DETECTED!</b>",
        "👑",
        "",
        (f"💵 <b>{_format_amount(sol_amount)} SOL</b>{usd_text}"
         if details.get("sol_amount_source") != "wallet_balance_delta_estimate"
         else f"💵 <b>≈{_format_amount(sol_amount)} SOL</b>{usd_text}"),
        f"🪙 {_format_amount(token_amount)} {escape(symbol)}",
        f"🔷 <code>{escape(buyer[:5] + '…' + buyer[-5:])}</code> | <a href=\"https://solscan.io/tx/{escape(signature, quote=True)}\">Txn</a>{holder_text}",
        f"🔼 Market Cap: {money(market_cap)}{change_text}",
    ]
    if details.get("is_trending"):
        lines.append("🟢 <b>TRENDING</b>")
    if volume_24h is not None:
        lines.append(f"📊 24h Volume: {money(volume_24h)}")
    if activity:
        lines.append(activity)
    text = "\\n".join(lines)
    chart_url = (market or {}).get("url") or f"https://dexscreener.com/solana/{mint}"
    buy_url = f"https://jup.ag/swap/SOL-{mint}"
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("🧾 Tx", url=f"https://solscan.io/tx/{signature}"),
        InlineKeyboardButton("📊 Chart", url=chart_url),
        InlineKeyboardButton("🛒 Buy", url=buy_url),
    ]])
    response = await _http.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": text, "parse_mode": "HTML",
              "disable_web_page_preview": True, "reply_markup": keyboard.to_dict()},
    )
    response.raise_for_status()


def _retry_delay_seconds(attempts: int) -> int:
    """Bounded exponential backoff for durable webhook event retries."""
    return min(900, 2 ** min(max(int(attempts) - 1, 0), 10))


async def enqueue_transaction(tx: dict[str, Any]) -> bool:
    """Persist a Helius event before acknowledging receipt; signatures are idempotent."""
    if _pool is None:
        raise RuntimeError("Database pool is not ready")
    signature = str(tx.get("signature") or "").strip()
    if not signature:
        return False
    inserted = await _pool.fetchval(
        """INSERT INTO helius_event_inbox(signature,payload)
           VALUES($1,$2::jsonb) ON CONFLICT(signature) DO NOTHING
           RETURNING TRUE""",
        signature, json.dumps(tx, separators=(",", ":")),
    )
    return bool(inserted)


async def _claim_inbox_event() -> asyncpg.Record | None:
    if _pool is None:
        return None
    return await _pool.fetchrow(
        """UPDATE helius_event_inbox SET status='processing',
               attempts=attempts+1,updated_at=NOW()
           WHERE id=(
             SELECT id FROM helius_event_inbox
             WHERE (status IN ('pending','failed') AND next_attempt_at <= NOW())
                OR (status='processing' AND updated_at < NOW() - INTERVAL '2 minutes')
             ORDER BY received_at LIMIT 1 FOR UPDATE SKIP LOCKED
           )
           RETURNING id,signature,payload,attempts"""
    )


async def _inbox_worker() -> None:
    """Retry persisted events independently of Helius' finite delivery window."""
    while True:
        event = None
        try:
            event = await _claim_inbox_event()
            if event is None:
                await asyncio.sleep(1)
                continue
            payload = event["payload"]
            tx = json.loads(payload) if isinstance(payload, str) else payload
            await process_transaction(tx)
            await _pool.execute(
                """UPDATE helius_event_inbox SET status='processed',processed_at=NOW(),
                       last_error=NULL,updated_at=NOW() WHERE id=$1""", event["id"]
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if event is not None and _pool is not None:
                delay = _retry_delay_seconds(event["attempts"])
                try:
                    await _pool.execute(
                        """UPDATE helius_event_inbox SET status='failed',
                               next_attempt_at=NOW()+($2::double precision * INTERVAL '1 second'),
                               last_error=$3,updated_at=NOW() WHERE id=$1""",
                        event["id"], delay, str(exc)[:1000],
                    )
                except Exception:
                    log.exception("Could not persist inbox retry state for %s", event["signature"])
            log.exception("Helius inbox worker iteration failed")
            await asyncio.sleep(1)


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
        log.info(
            "Parsed buy signature=%s mint=%s buyer=%s sol=%s tokens=%s amount_source=%s",
            signature, mint, details["buyer"], details["sol_amount"],
            details["token_amount"], details.get("sol_amount_source", "unknown"),
        )

        # Capture observed buyers only for mints currently in the organic
        # candidate set. These are enhanced-webhook observations, not a claim
        # of complete chain-wide coverage.
        is_trending = await _pool.fetchval(
            """SELECT EXISTS(
                 SELECT 1 FROM trending_snapshots
                 WHERE mint=$1 AND updated_at > NOW() - INTERVAL '15 minutes'
               )""", mint
        )
        details["is_trending"] = bool(is_trending)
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
        details["new_holder"] = not await _pool.fetchval(
            """SELECT EXISTS(SELECT 1 FROM seen_transactions
               WHERE mint=$1 AND buyer=$2)""", mint, details["buyer"]
        )
        await _pool.execute(
            """INSERT INTO seen_transactions
               (signature,mint,buyer,sol_amount,token_amount)
               VALUES($1,$2,$3,$4,$5)
               ON CONFLICT(signature,mint) DO NOTHING""",
            signature, mint, details["buyer"], details["sol_amount"],
            details["token_amount"],
        )
        activity = await _pool.fetchrow(
            """SELECT COUNT(*) AS buys, COALESCE(SUM(sol_amount),0) AS volume
               FROM seen_transactions
               WHERE mint=$1 AND created_at >= date_trunc('day', NOW())""", mint
        )
        details["buys_today"] = activity["buys"] if activity else None
        details["volume_today_sol"] = activity["volume"] if activity else None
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
                log.info(
                    "Buy alert delivered signature=%s mint=%s chat_id=%s",
                    signature, mint, chat_id,
                )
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
    queued = 0
    try:
        for tx in payload:
            if isinstance(tx, dict):
                queued += int(await enqueue_transaction(tx))
    except Exception as exc:
        log.exception("Helius event batch could not be durably queued")
        raise HTTPException(status_code=503, detail="Event could not be persisted; retry delivery") from exc
    return {"events_queued": queued, "events_received": len(payload)}
