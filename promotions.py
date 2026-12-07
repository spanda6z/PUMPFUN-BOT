"""Paid sponsored-channel publishing and promotion expiry.

Paid placements are always labelled and are never inserted into organic ranking data.
"""
from __future__ import annotations

import logging
import os
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from market import lookup_token
from payments import configured_min_liquidity

log = logging.getLogger(__name__)
TIERS = ("starter", "boost", "premium")


async def _reserve_next(pool, tier: str):
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))", f"promo-publish:{tier}"
            )
            slots = await conn.fetchval(
                "SELECT value FROM app_settings WHERE key=$1", f"promo_slots_{tier}"
            )
            try:
                capacity = max(0, int(slots)) if slots is not None else 0
            except (TypeError, ValueError):
                capacity = 0
            if capacity == 0:
                return None
            active = await conn.fetchval(
                """SELECT COUNT(*) FROM promotions
                   WHERE tier=$1 AND (
                     (status='live' AND ends_at > NOW()) OR status='publishing'
                   )""", tier
            )
            if int(active or 0) >= capacity:
                return None
            return await conn.fetchrow(
                """UPDATE promotions SET status='publishing',updated_at=NOW(),last_error=NULL
                   WHERE id=(
                     SELECT p.id FROM promotions p
                     JOIN orders o ON o.id=p.order_id
                     WHERE p.tier=$1 AND p.status='queued' AND o.status='paid'
                       AND NOT EXISTS(SELECT 1 FROM token_bans b WHERE b.mint=p.mint)
                     ORDER BY COALESCE(o.queue_joined_at,o.created_at) ASC,
                              p.created_at ASC LIMIT 1
                     FOR UPDATE OF p SKIP LOCKED
                   )
                   RETURNING id,order_id,mint,tier,ends_at""",
                tier,
            )


async def _notify_user(bot, user_id: int, text: str, reply_markup=None) -> bool:
    try:
        await bot.send_message(
            chat_id=user_id, text=text, parse_mode="HTML", reply_markup=reply_markup
        )
        return True
    except Exception:
        log.exception("Could not notify promotion customer %s", user_id)
        return False


async def _publish_one(context, promotion) -> None:
    pool = context.application.bot_data["db"]
    channel_id = os.getenv("TRENDING_CHANNEL_ID", "").strip()
    if not channel_id:
        return
    try:
        token = await lookup_token(promotion["mint"])
    except Exception as exc:
        log.warning("Market lookup failed for queued promotion %s: %s", promotion["id"], exc)
        await pool.execute(
            """UPDATE promotions SET status='queued',last_error=$2,updated_at=NOW()
               WHERE id=$1 AND status='publishing'""",
            promotion["id"], str(exc)[:1000],
        )
        return
    if not token:
        await pool.execute(
            """UPDATE promotions SET status='rejected',last_error='Token market pair not found',
               updated_at=NOW() WHERE id=$1 AND status='publishing'""",
            promotion["id"],
        )
        order = await pool.fetchrow(
            "SELECT user_id FROM orders WHERE id=$1", promotion["order_id"]
        )
        if order:
            await _notify_user(
                context.bot, order["user_id"],
                "Your paid promotion could not be published because the token no longer has a verifiable market pair. Please contact support for manual resolution.",
            )
        return
    if await pool.fetchval("SELECT 1 FROM token_bans WHERE mint=$1", promotion["mint"]):
        await pool.execute(
            """UPDATE promotions SET status='rejected',last_error='Token is owner-banned',
               updated_at=NOW() WHERE id=$1 AND status='publishing'""",
            promotion["id"],
        )
        return
    minimum_liquidity = float(await configured_min_liquidity(pool))
    liquidity = float(token.get("liquidity_usd") or 0)
    if liquidity < minimum_liquidity:
        await pool.execute(
            """UPDATE promotions SET status='rejected',
               last_error='Token fell below minimum liquidity at publish time',
               updated_at=NOW() WHERE id=$1 AND status='publishing'""",
            promotion["id"],
        )
        order = await pool.fetchrow(
            "SELECT user_id FROM orders WHERE id=$1", promotion["order_id"]
        )
        if order:
            await _notify_user(
                context.bot, order["user_id"],
                "Your paid promotion is held because the token no longer meets the minimum liquidity screening. Please contact support for manual resolution.",
            )
        return

    name = escape(str(token.get("name") or "Unknown"))
    symbol = escape(str(token.get("symbol") or "TOKEN"))
    mint = escape(str(promotion["mint"]))
    market_url = str(token.get("url") or "")
    order_details = await pool.fetchrow(
        "SELECT duration_hours,custom_url,media_file_id,pin_addon FROM orders WHERE id=$1",
        promotion["order_id"],
    )
    duration_hours = int(order_details["duration_hours"] or 3) if order_details else 3
    custom_url = str(order_details["custom_url"] or "").strip() if order_details else ""
    media_file_id = str(order_details["media_file_id"] or "").strip() if order_details else ""
    pin_addon = bool(order_details["pin_addon"]) if order_details else False
    rows = [
        "💎💎 <b>PROMOTED</b>",
        f"<b>{name} ({symbol})</b>",
        f"<i>Sponsored · {duration_hours} hours</i>",
        f"Market cap/FDV: ${float(token.get('market_cap_usd') or 0):,.0f}",
        f"CA: <code>{mint}</code>",
        "<i>Paid promotion, not organic trending.</i>",
    ]
    buttons = []
    try:
        bot_username = (await context.bot.get_me()).username
    except Exception:
        bot_username = None
    if bot_username:
        buttons.append(InlineKeyboardButton(
            "🛒 Buy", url=f"https://t.me/{bot_username}?start=promote_{promotion['mint']}"
        ))
    if market_url.startswith("https://dexscreener.com/solana/"):
        buttons.append(InlineKeyboardButton("📈 Chart", url=market_url))
    if custom_url.startswith("https://"):
        buttons.append(InlineKeyboardButton("🌐 Website", url=custom_url))
    keyboard = InlineKeyboardMarkup([buttons]) if buttons else None
    try:
        post_text = "\n".join(rows)
        if media_file_id:
            sent = await context.bot.send_photo(
                chat_id=channel_id, photo=media_file_id, caption=post_text,
                parse_mode="HTML", reply_markup=keyboard,
            )
        else:
            sent = await context.bot.send_message(
                chat_id=channel_id, text=post_text, parse_mode="HTML",
                reply_markup=keyboard, disable_web_page_preview=True,
            )
    except Exception as exc:
        # Telegram timeouts may happen after the platform accepted the message.
        # Do not blindly retry and risk duplicate paid posts; send to manual review.
        await pool.execute(
            """UPDATE promotions SET status='publish_uncertain',last_error=$2,updated_at=NOW()
               WHERE id=$1 AND status='publishing'""",
            promotion["id"], str(exc)[:1000],
        )
        owner = os.getenv("OWNER_TELEGRAM_ID", "").strip()
        if owner.isdigit():
            await _notify_user(
                context.bot, int(owner),
                f"⚠️ Promotion {promotion['id']} has an uncertain Telegram publish result. Check the channel before manually retrying.",
            )
        return

    await pool.execute(
        """UPDATE promotions SET status='live',channel_message_id=$2,
           starts_at=NOW(),ends_at=NOW()+(
             SELECT duration_hours * INTERVAL '1 hour'
             FROM orders WHERE id=$3
           ),pinned_until=CASE WHEN tier='premium' THEN NOW()+(
             SELECT duration_hours * INTERVAL '1 hour'
             FROM orders WHERE id=$3
           ) WHEN (SELECT pin_addon FROM orders WHERE id=$3) THEN NOW()+INTERVAL '1 hour'
             ELSE NULL END,
           reposted_at=CASE WHEN tier='boost' THEN NOW() ELSE reposted_at END,
           updated_at=NOW(),last_error=NULL
           WHERE id=$1 AND status='publishing'""",
        promotion["id"], sent.message_id, promotion["order_id"],
    )
    if promotion["tier"] == "premium" or pin_addon:
        try:
            await context.bot.pin_chat_message(
                chat_id=channel_id, message_id=sent.message_id,
                disable_notification=True,
            )
        except Exception:
            log.exception("Could not pin premium promotion %s", promotion["id"])
    order = await pool.fetchrow(
        "SELECT user_id FROM orders WHERE id=$1", promotion["order_id"]
    )
    if order:
        await _notify_user(
            context.bot, order["user_id"],
            f"✅ Your sponsored promotion for <code>{mint}</code> is now live in the trending channel.",
        )


async def _repost_due_boosts(context, pool, channel_id: str) -> None:
    """Refresh live Boost placements hourly without changing their paid end time."""
    due = await pool.fetch(
        """UPDATE promotions p SET reposted_at=NOW(),updated_at=NOW()
           FROM orders o
           WHERE o.id=p.order_id AND p.tier='boost' AND p.status='live'
             AND p.ends_at>NOW()
             AND (p.reposted_at IS NULL OR p.reposted_at<=NOW()-INTERVAL '1 hour')
           RETURNING p.id,p.mint,p.channel_message_id,o.duration_hours,
                     o.custom_url,o.media_file_id"""
    )
    for row in due:
        try:
            token = await lookup_token(row["mint"])
            if not token:
                raise RuntimeError("Market pair unavailable during Boost repost")
            name = escape(str(token.get("name") or "Unknown"))
            symbol = escape(str(token.get("symbol") or "TOKEN"))
            mint = escape(str(row["mint"]))
            duration = int(row["duration_hours"] or 3)
            chart = str(token.get("url") or "")
            custom_url = str(row["custom_url"] or "").strip()
            buttons = []
            bot_username = (await context.bot.get_me()).username
            if bot_username:
                buttons.append(InlineKeyboardButton(
                    "🛒 Buy", url=f"https://t.me/{bot_username}?start=promote_{row['mint']}"
                ))
            if chart.startswith("https://dexscreener.com/solana/"):
                buttons.append(InlineKeyboardButton("📈 Chart", url=chart))
            if custom_url.startswith("https://"):
                buttons.append(InlineKeyboardButton("🌐 Website", url=custom_url))
            keyboard = InlineKeyboardMarkup([buttons]) if buttons else None
            caption = "\n".join([
                "💎💎 <b>PROMOTED</b>",
                f"<b>{name} ({symbol})</b>",
                f"<i>Sponsored · {duration} hours</i>",
                f"Market cap/FDV: ${float(token.get('market_cap_usd') or 0):,.0f}",
                f"CA: <code>{mint}</code>",
                "<i>Paid promotion, not organic trending.</i>",
            ])
            if row["media_file_id"]:
                sent = await context.bot.send_photo(
                    chat_id=channel_id, photo=row["media_file_id"],
                    caption=caption, parse_mode="HTML", reply_markup=keyboard,
                )
            else:
                sent = await context.bot.send_message(
                    chat_id=channel_id, text=caption, parse_mode="HTML",
                    reply_markup=keyboard, disable_web_page_preview=True,
                )
            if row["channel_message_id"]:
                try:
                    await context.bot.delete_message(
                        chat_id=channel_id, message_id=row["channel_message_id"]
                    )
                except Exception:
                    log.exception("Could not delete previous Boost post %s", row["id"])
            await pool.execute(
                """UPDATE promotions SET channel_message_id=$2,reposted_at=NOW(),updated_at=NOW()
                   WHERE id=$1 AND status='live'""",
                row["id"], sent.message_id,
            )
        except Exception:
            log.exception("Boost hourly repost failed for promotion %s", row["id"])
            await pool.execute(
                """UPDATE promotions SET reposted_at=NOW()-INTERVAL '55 minutes'
                   WHERE id=$1 AND status='live'""",
                row["id"],
            )


async def promotion_lifecycle_job(context) -> None:
    pool = context.application.bot_data.get("db")
    channel_id = os.getenv("TRENDING_CHANNEL_ID", "").strip()
    if not pool:
        return
    try:
        banned_queued = await pool.fetch(
            """UPDATE promotions p SET status='rejected',
               last_error='Token is owner-banned',updated_at=NOW()
               FROM orders o
               WHERE o.id=p.order_id AND p.status='queued'
                 AND EXISTS(SELECT 1 FROM token_bans b WHERE b.mint=p.mint)
               RETURNING o.user_id,p.mint"""
        )
        for row in banned_queued:
            await _notify_user(
                context.bot, row["user_id"],
                f"Your paid promotion for <code>{escape(str(row['mint']))}</code> was stopped because the token was blocked by the owner. Contact support for manual resolution.",
            )

        # A process crash during Telegram send is ambiguous. Escalate rather than
        # resending and potentially double-publishing a paid placement.
        uncertain = await pool.fetch(
            """UPDATE promotions SET status='publish_uncertain',
               last_error=COALESCE(last_error,'Publisher stopped during send'),
               updated_at=NOW()
               WHERE status='publishing' AND updated_at < NOW()-INTERVAL '5 minutes'
               RETURNING id"""
        )
        owner = os.getenv("OWNER_TELEGRAM_ID", "").strip()
        if uncertain and owner.isdigit():
            await _notify_user(
                context.bot, int(owner),
                "⚠️ One or more paid promotion publishes have uncertain outcomes. Review promotion IDs: "
                + ", ".join(str(row["id"]) for row in uncertain[:10]),
            )

        reminders_due = await pool.fetch(
            """UPDATE promotions p SET reminder_sent_at=NOW(),updated_at=NOW()
               FROM orders o
               WHERE o.id=p.order_id AND p.status='live'
                 AND p.ends_at>NOW() AND p.ends_at<=NOW()+INTERVAL '15 minutes'
                 AND p.reminder_sent_at IS NULL
               RETURNING p.id,o.user_id,p.mint,p.tier"""
        )
        for reminder in reminders_due:
            delivered = await _notify_user(
                context.bot, reminder["user_id"],
                "⏰ Your paid promotion for "
                f"<code>{escape(str(reminder['mint']))}</code> ends in about 15 minutes. "
                "You can extend it with the same tier and duration.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton(
                        "Extend promotion", callback_data=f"extend:{reminder['id']}"
                    )
                ]]),
            )
            if not delivered:
                await pool.execute(
                    "UPDATE promotions SET reminder_sent_at=NULL WHERE id=$1 AND status='live'",
                    reminder["id"],
                )

        # One-hour pin add-ons must unpin while the paid promotion itself
        # remains live. Premium's package pin lasts for the full package duration.
        pin_addons_due = await pool.fetch(
            """UPDATE promotions p SET pinned_until=NULL,updated_at=NOW()
               FROM orders o
               WHERE o.id=p.order_id AND p.status='live'
                 AND p.tier <> 'premium' AND o.pin_addon=TRUE
                 AND p.pinned_until IS NOT NULL AND p.pinned_until <= NOW()
               RETURNING p.id,p.channel_message_id"""
        )
        for pin_row in pin_addons_due:
            if not pin_row["channel_message_id"] or not channel_id:
                continue
            try:
                await context.bot.unpin_chat_message(
                    chat_id=channel_id, message_id=pin_row["channel_message_id"]
                )
            except Exception:
                log.exception("Could not unpin one-hour add-on for promotion %s", pin_row["id"])
                await pool.execute(
                    """UPDATE promotions SET pinned_until=NOW()+INTERVAL '5 minutes'
                       WHERE id=$1 AND status='live' AND pinned_until IS NULL""",
                    pin_row["id"],
                )

        expired = await pool.fetch(
            """UPDATE promotions p SET status='expired',expiry_edit_pending=TRUE,updated_at=NOW()
               FROM orders o
               WHERE o.id=p.order_id AND p.status='live' AND p.ends_at <= NOW()
               RETURNING p.id,o.user_id,p.mint,p.tier,p.channel_message_id,o.pin_addon"""
        )
        for row in expired:
            if (row["tier"] == "premium" or row["pin_addon"]) and row["channel_message_id"] and channel_id:
                try:
                    await context.bot.unpin_chat_message(
                        chat_id=channel_id, message_id=row["channel_message_id"]
                    )
                except Exception:
                    log.exception("Could not unpin expired premium promotion %s", row["id"])
            await _notify_user(
                context.bot, row["user_id"],
                f"Your sponsored promotion for <code>{escape(str(row['mint']))}</code> has ended.",
            )

        # Telegram edits are retried until acknowledged by the API. Editing the
        # same message to the same text is idempotent after a process crash.
        pending_expiry_edits = await pool.fetch(
            """SELECT id,channel_message_id FROM promotions
               WHERE status='expired' AND expiry_edit_pending=TRUE
               ORDER BY updated_at ASC LIMIT 50"""
        )
        for row in pending_expiry_edits:
            if not channel_id or not row["channel_message_id"]:
                continue
            try:
                await context.bot.edit_message_text(
                    chat_id=channel_id, message_id=row["channel_message_id"],
                    text="⚪ <b>SPONSORED PROMOTION ENDED</b>\nThis paid placement has expired.",
                    parse_mode="HTML", reply_markup=None, disable_web_page_preview=True,
                )
                await pool.execute(
                    """UPDATE promotions SET expiry_edit_pending=FALSE,updated_at=NOW()
                       WHERE id=$1 AND status='expired'""",
                    row["id"],
                )
            except Exception:
                log.exception("Could not mark expired promotion %s in channel; will retry", row["id"])

        if channel_id and os.getenv("ENABLE_PROMOTION_CHECKOUT", "false").strip().lower() in {"1", "true", "yes"}:
            await _repost_due_boosts(context, pool, channel_id)
            for tier in TIERS:
                promotion = await _reserve_next(pool, tier)
                if promotion:
                    await _publish_one(context, promotion)
    except Exception:
        log.exception("Promotion lifecycle job failed")
