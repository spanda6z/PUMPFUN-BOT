"""Promotion order wallet generation and finalized Solana payment reconciliation.

Customer deposit keys are encrypted at rest with WALLET_ENCRYPTION_KEY.
This module intentionally does not sign, sweep, or spend customer funds.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

import asyncpg
import httpx
from cryptography.fernet import Fernet
from solders.keypair import Keypair

log = logging.getLogger(__name__)
LAMPORTS_PER_SOL = 1_000_000_000
TIER_DURATIONS = {"starter": 6, "boost": 12, "premium": 24}
ALLOWED_DURATIONS = (3, 6, 12, 24)


class PaymentConfigurationError(RuntimeError):
    pass


def _wallet_cipher() -> Fernet:
    key = os.getenv("WALLET_ENCRYPTION_KEY", "").strip()
    if not key:
        raise PaymentConfigurationError("WALLET_ENCRYPTION_KEY is not configured")
    try:
        return Fernet(key.encode())
    except Exception as exc:
        raise PaymentConfigurationError("WALLET_ENCRYPTION_KEY is invalid") from exc


def sol_to_lamports(amount: Decimal) -> int:
    if not amount.is_finite() or amount <= 0:
        raise ValueError("Payment amount must be positive")
    lamports = amount * LAMPORTS_PER_SOL
    if lamports != lamports.to_integral_value():
        raise ValueError("Payment amount has sub-lamport precision")
    return int(lamports)


def classify_payment(
    total_lamports: int, expected_lamports: int,
    payment_time: datetime, expires_at: datetime,
    *, now: datetime | None = None,
) -> str:
    """Classify a finalized transfer using chain time and order deadline."""
    if payment_time > expires_at:
        return "late"
    if total_lamports < expected_lamports:
        current_time = now or datetime.now(timezone.utc)
        return "underpaid" if current_time <= expires_at else "expired"
    if total_lamports == expected_lamports:
        return "paid"
    return "overpaid"


async def configured_min_liquidity(pool: asyncpg.Pool) -> Decimal:
    value = await pool.fetchval(
        "SELECT value FROM app_settings WHERE key='promo_min_liquidity_usd'"
    )
    try:
        amount = Decimal(str(value if value is not None else "5000"))
        if not amount.is_finite() or amount < 0:
            raise ValueError("invalid minimum liquidity")
        return amount
    except Exception:
        log.exception("Invalid configured promotion minimum liquidity")
        return Decimal("5000")


async def configured_price(
    pool: asyncpg.Pool, tier: str, duration_hours: int | None = None,
) -> Decimal | None:
    if tier not in TIER_DURATIONS:
        raise ValueError("Unknown promotion tier")
    if duration_hours is not None and duration_hours not in ALLOWED_DURATIONS:
        raise ValueError("Unsupported promotion duration")
    key = f"promo_price_{tier}_{duration_hours}h" if duration_hours else f"promo_price_{tier}"
    value = await pool.fetchval("SELECT value FROM app_settings WHERE key=$1", key)
    if value is None and duration_hours is not None:
        value = await pool.fetchval(
            "SELECT value FROM app_settings WHERE key=$1", f"promo_price_{tier}"
        )
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount <= 0:
            return None
        return amount
    except Exception:
        log.exception("Invalid configured promotion price for %s", tier)
        return None


async def create_promotion_order(
    pool: asyncpg.Pool, user_id: int, mint: str, tier: str,
    price_lamports: int, *, duration_hours: int | None = None,
    lifetime_minutes: int = 30, add_on_lamports: int = 0,
    package_price_lamports: int | None = None,
    custom_url: str | None = None, media_file_id: str | None = None,
    pin_addon: bool = False, extension_of_promotion_id: UUID | None = None,
) -> dict:
    if tier not in TIER_DURATIONS:
        raise ValueError("Unknown promotion tier")
    duration = duration_hours if duration_hours is not None else TIER_DURATIONS[tier]
    if duration not in ALLOWED_DURATIONS:
        raise ValueError("Unsupported promotion duration")
    if (price_lamports <= 0 or add_on_lamports < 0
            or add_on_lamports > price_lamports
            or lifetime_minutes < 1 or lifetime_minutes > 120):
        raise ValueError("Invalid order amount or lifetime")
    if package_price_lamports is None:
        package_price_lamports = price_lamports - add_on_lamports
    if package_price_lamports <= 0 or package_price_lamports + add_on_lamports != price_lamports:
        raise ValueError("Package and add-on amounts do not match total")
    if not os.getenv("SOLANA_RPC_URL", "").strip():
        raise PaymentConfigurationError("SOLANA_RPC_URL is not configured")
    cipher = _wallet_cipher()
    async with pool.acquire() as conn:
        async with conn.transaction():
            # Prevent double-clicks from creating multiple deposit addresses and
            # cap the number of simultaneous open orders per customer.
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))", f"promo-user:{user_id}"
            )
            existing = await conn.fetchrow(
                """SELECT id,wallet_address,amount_lamports,paid_lamports,duration_hours,expires_at,tier
                   FROM orders
                   WHERE user_id=$1 AND mint=$2 AND tier=$3 AND duration_hours=$4
                     AND add_on_lamports=$5
                     AND custom_url IS NOT DISTINCT FROM $6
                     AND media_file_id IS NOT DISTINCT FROM $7
                     AND pin_addon=$8
                     AND extension_of_promotion_id IS NOT DISTINCT FROM $9
                     AND status IN ('awaiting_payment','underpaid')
                     AND expires_at > NOW()
                   ORDER BY created_at DESC LIMIT 1 FOR UPDATE""",
                user_id, mint, tier, duration, add_on_lamports, custom_url, media_file_id,
                pin_addon, extension_of_promotion_id,
            )
            if existing:
                return {
                    "id": existing["id"],
                    "wallet_address": existing["wallet_address"],
                    "amount_lamports": max(
                        0, int(existing["amount_lamports"]) - int(existing["paid_lamports"] or 0)
                    ),
                    "amount_sol": Decimal(max(
                        0, int(existing["amount_lamports"]) - int(existing["paid_lamports"] or 0)
                    )) / Decimal(LAMPORTS_PER_SOL),
                    "duration_hours": int(existing["duration_hours"]),
                    "expires_at": existing["expires_at"],
                    "tier": existing["tier"],
                }
            open_orders = await conn.fetchval(
                """SELECT COUNT(*) FROM orders
                   WHERE user_id=$1 AND status IN ('awaiting_payment','underpaid')
                     AND expires_at > NOW()""",
                user_id,
            )
            if int(open_orders or 0) >= 3:
                raise ValueError("You already have three open promotion orders")
            open_mint_orders = await conn.fetchval(
                """SELECT COUNT(*) FROM orders
                   WHERE mint=$1 AND status IN ('awaiting_payment','underpaid')
                     AND expires_at > NOW()""",
                mint,
            )
            if int(open_mint_orders or 0) >= 10:
                raise ValueError("This coin already has the maximum number of open promotion orders")
            keypair = Keypair()
            address = str(keypair.pubkey())
            encrypted_secret = cipher.encrypt(keypair.to_bytes()).decode("ascii")
            order_id = uuid4()
            await conn.execute(
                """INSERT INTO orders
                   (id,user_id,mint,tier,duration_hours,amount_lamports,wallet_address,
                    encrypted_secret,status,expires_at,package_price_sol,add_on_lamports,
                    custom_url,media_file_id,pin_addon,extension_of_promotion_id)
                   VALUES($1,$2,$3,$4,$5,$6,$7,$8,'awaiting_payment',
                          NOW() + ($9::int * INTERVAL '1 minute'),$10,$11,$12,$13,$14,$15)""",
                order_id, user_id, mint, tier, duration, price_lamports,
                address, encrypted_secret, lifetime_minutes,
                Decimal(package_price_lamports) / Decimal(LAMPORTS_PER_SOL),
                add_on_lamports, custom_url, media_file_id, pin_addon,
                extension_of_promotion_id,
            )
            expiry = await conn.fetchval("SELECT expires_at FROM orders WHERE id=$1", order_id)
    return {
        "id": order_id,
        "wallet_address": address,
        "amount_lamports": price_lamports,
        "amount_sol": Decimal(price_lamports) / Decimal(LAMPORTS_PER_SOL),
        "duration_hours": duration,
        "expires_at": expiry,
        "tier": tier,
    }

async def _rpc(client: httpx.AsyncClient, method: str, params: list) -> dict:
    endpoint = os.getenv("SOLANA_RPC_URL", "").strip()
    if not endpoint:
        raise PaymentConfigurationError("SOLANA_RPC_URL is not configured")
    response = await client.post(
        endpoint,
        json={"jsonrpc": "2.0", "id": "pumpfun-payment-watch", "method": method, "params": params},
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("error"):
        raise RuntimeError(f"Solana RPC {method} failed: {payload['error']}")
    return payload.get("result")


async def _finalized_deposit(
    client: httpx.AsyncClient, signature: str, wallet: str,
) -> tuple[int, int | None] | None:
    tx = await _rpc(client, "getTransaction", [
        signature,
        {"encoding": "jsonParsed", "commitment": "finalized", "maxSupportedTransactionVersion": 0},
    ])
    if not tx or not tx.get("meta") or tx["meta"].get("err") is not None:
        return None
    message = (tx.get("transaction") or {}).get("message") or {}
    meta = tx.get("meta") or {}
    # A positive balance delta is not sufficient proof of a customer payment:
    # rent refunds, account closure proceeds, or unrelated credits can also
    # increase a fresh order wallet. Require an explicit System Program SOL
    # transfer whose destination is this exact per-order wallet.
    instructions = list(message.get("instructions") or [])
    for group in meta.get("innerInstructions") or []:
        instructions.extend(group.get("instructions") or [])

    transferred = 0
    for instruction in instructions:
        parsed = instruction.get("parsed") or {}
        info = parsed.get("info") or {}
        if (
            instruction.get("program") == "system"
            and parsed.get("type") == "transfer"
            and info.get("destination") == wallet
        ):
            try:
                amount = int(info.get("lamports") or 0)
            except (TypeError, ValueError):
                return None
            if amount <= 0:
                return None
            transferred += amount

    if transferred <= 0:
        return None

    keys = message.get("accountKeys") or []
    addresses = [
        item.get("pubkey") if isinstance(item, dict) else item for item in keys
    ]
    try:
        index = addresses.index(wallet)
        pre = int((meta.get("preBalances") or [])[index])
        post = int((meta.get("postBalances") or [])[index])
    except (ValueError, IndexError, TypeError):
        return None
    # The net wallet credit must cover the explicit transfer. Record the
    # instruction amount, not the whole balance delta, to avoid crediting
    # unrelated same-transaction balance changes as customer payment.
    if post - pre < transferred:
        return None
    return transferred, tx.get("blockTime")


async def verify_finalized_refund(
    client: httpx.AsyncClient, signature: str, treasury: str,
    recipient: str, expected_lamports: int,
) -> int | None:
    """Verify an explicit finalized System Program transfer from treasury to recipient.

    Balance deltas alone are insufficient: unrelated credits/debits in the same
    transaction could otherwise be mistaken for a refund.
    """
    if not treasury or treasury == recipient or expected_lamports <= 0:
        return None
    tx = await _rpc(client, "getTransaction", [
        signature,
        {"encoding": "jsonParsed", "commitment": "finalized", "maxSupportedTransactionVersion": 0},
    ])
    if not tx or not tx.get("meta") or tx["meta"].get("err") is not None:
        return None

    message = (tx.get("transaction") or {}).get("message") or {}
    meta = tx.get("meta") or {}
    instructions = list(message.get("instructions") or [])
    for group in meta.get("innerInstructions") or []:
        instructions.extend(group.get("instructions") or [])

    transferred = 0
    for instruction in instructions:
        parsed = instruction.get("parsed") or {}
        info = parsed.get("info") or {}
        if (
            instruction.get("program") == "system"
            and parsed.get("type") == "transfer"
            and info.get("source") == treasury
            and info.get("destination") == recipient
        ):
            try:
                transferred += int(info.get("lamports") or 0)
            except (TypeError, ValueError):
                return None

    if transferred != expected_lamports:
        return None

    keys = message.get("accountKeys") or []
    addresses = [
        item.get("pubkey") if isinstance(item, dict) else item for item in keys
    ]
    try:
        recipient_index = addresses.index(recipient)
        treasury_index = addresses.index(treasury)
        pre = meta["preBalances"]
        post = meta["postBalances"]
        recipient_delta = int(post[recipient_index]) - int(pre[recipient_index])
        treasury_delta = int(post[treasury_index]) - int(pre[treasury_index])
    except (ValueError, IndexError, KeyError, TypeError):
        return None
    if recipient_delta < expected_lamports or treasury_delta > -expected_lamports:
        return None
    return tx.get("blockTime")


def _late_payment_review_status(current_status: str) -> str:
    """Late deposits must not downgrade an order already fully paid."""
    if current_status in {"paid", "overpaid"}:
        return current_status
    return "late_payment_review"


async def reconcile_order(
    pool: asyncpg.Pool, client: httpx.AsyncClient, order: asyncpg.Record,
) -> int:
    """Record finalized deposits idempotently and advance the order state."""
    # Solana RPC permits up to 1,000 signatures per page. A per-order
    # deposit wallet is normally quiet, but a larger page reduces the chance
    # that unrelated spam pushes a legitimate deposit out of the scan window.
    signatures = await _rpc(client, "getSignaturesForAddress", [
        order["wallet_address"], {"limit": 1000, "commitment": "finalized"},
    ])
    added = 0
    for item in signatures or []:
        signature = item.get("signature")
        if not signature or item.get("err") is not None:
            continue
        exists = await pool.fetchval("SELECT 1 FROM payments WHERE signature=$1 AND order_id=$2", signature, order["id"])
        if exists:
            continue
        deposit = await _finalized_deposit(client, signature, order["wallet_address"])
        if not deposit:
            continue
        lamports, block_time = deposit
        async with pool.acquire() as conn:
            async with conn.transaction():
                current = await conn.fetchrow(
                    "SELECT * FROM orders WHERE id=$1 FOR UPDATE", order["id"]
                )
                if not current:
                    continue
                payment_time = (
                    datetime.fromtimestamp(block_time, timezone.utc)
                    if block_time is not None else datetime.now(timezone.utc)
                )
                # Finalized chain block time decides whether a transfer arrived
                # before the deadline, even if the next poll runs after expiry.
                late = payment_time > current["expires_at"]
                payment_status = "late" if late else "confirmed"
                claimed = await conn.fetchval(
                    """INSERT INTO payment_signature_claims(signature,order_id)
                       VALUES($1,$2) ON CONFLICT(signature) DO NOTHING RETURNING TRUE""",
                    signature, current["id"],
                )
                if not claimed:
                    continue
                inserted = await conn.fetchval(
                    """INSERT INTO payments(signature,order_id,lamports,status,raw,block_time)
                       VALUES($1,$2,$3,$4,$5::jsonb,$6)
                       ON CONFLICT(signature,order_id) DO NOTHING
                       RETURNING TRUE""",
                    signature, current["id"], lamports, payment_status,
                    json.dumps({"destination_delta_lamports": lamports}), block_time,
                )
                if not inserted:
                    continue
                if late:
                    late_status = _late_payment_review_status(current["status"])
                    if late_status == "late_payment_review":
                        await conn.execute(
                            """UPDATE orders SET status='late_payment_review',updated_at=NOW()
                               WHERE id=$1""", current["id"]
                        )
                    added += 1
                    continue
                total = int(current["paid_lamports"]) + lamports
                expected = int(current["amount_lamports"])
                new_status = classify_payment(
                    total, expected, payment_time, current["expires_at"]
                )
                if new_status == "late":
                    raise RuntimeError("Late payment classification changed during transaction")
                await conn.execute(
                    """UPDATE orders SET paid_lamports=$2,status=$3,
                       confirmed_at=CASE WHEN $3 IN ('paid','overpaid')
                                         THEN COALESCE(confirmed_at,NOW()) ELSE confirmed_at END
                       ,updated_at=NOW() WHERE id=$1""",
                    current["id"], total, new_status,
                )
                if new_status in ("paid", "overpaid"):
                    if new_status == "paid" and current["extension_of_promotion_id"]:
                        extended = await conn.fetchval(
                            """UPDATE promotions
                               SET ends_at=GREATEST(ends_at,NOW())+($2::int * INTERVAL '1 hour'),
                                   pinned_until=CASE WHEN tier='premium'
                                     THEN GREATEST(COALESCE(pinned_until,ends_at),NOW())
                                          +($2::int * INTERVAL '1 hour')
                                     ELSE pinned_until END,
                                   reminder_sent_at=NULL,updated_at=NOW()
                               WHERE id=$1 AND status='live'
                               RETURNING id""",
                            current["extension_of_promotion_id"], current["duration_hours"],
                        )
                        if not extended:
                            # If the original placement ended while checkout was
                            # pending, queue a fresh paid placement rather than
                            # silently crediting an extension that cannot go live.
                            await conn.execute(
                                """INSERT INTO promotions(id,order_id,mint,tier,starts_at,ends_at,status)
                                   VALUES($1,$2,$3,$4,NOW(),NOW()+($5::int * INTERVAL '1 hour'),'queued')
                                   ON CONFLICT(order_id) DO NOTHING""",
                                uuid4(), current["id"], current["mint"], current["tier"],
                                current["duration_hours"],
                            )
                    else:
                        promotion_status = "queued" if new_status == "paid" else "payment_review"
                        await conn.execute(
                            """INSERT INTO promotions(id,order_id,mint,tier,starts_at,ends_at,status)
                               VALUES($1,$2,$3,$4,NOW(),NOW()+($5::int * INTERVAL '1 hour'),$6)
                               ON CONFLICT(order_id) DO NOTHING""",
                            uuid4(), current["id"], current["mint"], current["tier"],
                            current["duration_hours"], promotion_status,
                        )
                added += 1
    return added


async def payment_watch_job(context) -> None:
    pool = context.application.bot_data.get("db")
    client = context.application.bot_data.get("payment_http")
    if not pool or not client or not os.getenv("SOLANA_RPC_URL"):
        return
    try:
        # Expire unpaid/part-paid orders; retain them briefly to classify late deposits.
        await pool.execute(
            """UPDATE orders SET status='expired'
               ,updated_at=NOW()
               WHERE status IN ('awaiting_payment','underpaid') AND expires_at < NOW()"""
        )
        orders = await pool.fetch(
            """SELECT * FROM orders
               WHERE expires_at > NOW() - INTERVAL '24 hours'
                 AND (
                   (status IN ('awaiting_payment','underpaid')
                    AND (payment_checked_at IS NULL
                         OR payment_checked_at < NOW()-INTERVAL '15 seconds'))
                   OR
                   (status IN ('expired','paid','overpaid','late_payment_review')
                    AND (payment_checked_at IS NULL
                         OR payment_checked_at < NOW()-INTERVAL '5 minutes'))
                 )
               ORDER BY payment_checked_at ASC NULLS FIRST,created_at ASC LIMIT 100"""
        )
        for order in orders:
            try:
                await reconcile_order(pool, client, order)
            except Exception:
                log.exception("Payment reconciliation failed for order %s", order["id"])
            finally:
                await pool.execute(
                    "UPDATE orders SET payment_checked_at=NOW() WHERE id=$1",
                    order["id"],
                )
        # Notify users only when the persisted order status changes; failed
        # Telegram sends remain eligible for retry on the next watcher tick.
        # Claim notices atomically so multiple bot workers cannot send the
        # same Telegram status update concurrently. Failed sends become
        # eligible again after the two-minute lease expires.
        pending_notices = await pool.fetch(
            """WITH pending AS (
                   SELECT id FROM orders
                   WHERE status IS DISTINCT FROM notified_status
                     AND created_at > NOW() - INTERVAL '7 days'
                     AND (notification_claimed_at IS NULL
                          OR notification_claimed_at < NOW()-INTERVAL '2 minutes')
                   ORDER BY created_at
                   LIMIT 100
                   FOR UPDATE SKIP LOCKED
               )
               UPDATE orders o SET notification_claimed_at=NOW()
               FROM pending
               WHERE o.id=pending.id
               RETURNING o.id,o.user_id,o.mint,o.tier,o.status,o.amount_lamports,
                         o.paid_lamports,o.wallet_address,o.expires_at"""
        )
        for row in pending_notices:
            paid = int(row["paid_lamports"] or 0) / LAMPORTS_PER_SOL
            due = int(row["amount_lamports"]) / LAMPORTS_PER_SOL
            if row["status"] == "underpaid":
                message = (
                    f"Payment partially received for your {row['tier']} promotion. "
                    f"Received {paid:.9f}/{due:.9f} SOL. Send the remaining amount to "
                    f"<code>{row['wallet_address']}</code> before "
                    f"{row['expires_at'].strftime('%Y-%m-%d %H:%M UTC')}."
                )
            elif row["status"] == "paid":
                message = (
                    f"✅ Payment confirmed for <code>{row['mint']}</code>. "
                    "Your promotion is queued for a sponsored channel slot."
                )
            elif row["status"] == "overpaid":
                message = (
                    f"Payment received, but {paid-due:.9f} SOL is above the order amount. "
                    "Your promotion is held for manual payment review. Contact support."
                )
            elif row["status"] == "late_payment_review":
                message = (
                    "A SOL transfer reached your expired order wallet. It has been recorded "
                    "for manual review and has not been credited automatically. Contact support."
                )
            elif row["status"] == "expired":
                message = (
                    f"Your promotion payment window expired before the full amount was received. "
                    f"Recorded payments: {paid:.9f}/{due:.9f} SOL. Do not send more SOL to this order address; "
                    "contact support if you believe a transfer is missing."
                )
            else:
                continue
            try:
                await context.bot.send_message(
                    chat_id=row["user_id"], text=message, parse_mode="HTML",
                    disable_web_page_preview=True,
                )
                await pool.execute(
                    """UPDATE orders SET notified_status=$2,notification_claimed_at=NULL
                       WHERE id=$1 AND status=$2""",
                    row["id"], row["status"],
                )
            except Exception:
                log.exception("Could not notify user %s about order %s", row["user_id"], row["id"])
    except Exception:
        log.exception("Payment watcher job failed")
