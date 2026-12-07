"""Pumpfun Bot — Stage 1: async Telegram bot skeleton and DM navigation."""
from __future__ import annotations

import logging
import ipaddress
from dotenv import load_dotenv
import os
from html import escape
import re
import time
from urllib.parse import urlsplit
import httpx
from decimal import Decimal, InvalidOperation
from uuid import UUID
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from db import create_pool, migrate, save_group, set_tracked_token, get_group
from market import lookup_token
from trending import collect_organic_trending, get_organic_leaderboard
from helius_poll import poll_helius_job
from helius import sync_helius_webhook, HeliusConfigError
from payments import (
    configured_price, configured_min_liquidity, create_promotion_order, payment_watch_job,
    PaymentConfigurationError, sol_to_lamports, verify_finalized_refund,
)
from promotions import promotion_lifecycle_job
from telegram.ext import (
    Application, CallbackQueryHandler, ChatMemberHandler, CommandHandler, ContextTypes,
    MessageHandler, filters,
)

load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# Telegram bot tokens are embedded in Bot API URL paths. HTTPX INFO logs those
# full URLs, which would disclose the token in Railway logs.
for _logger_name in ("httpx", "httpcore"):
    logging.getLogger(_logger_name).setLevel(logging.WARNING)
log = logging.getLogger("pumpfun_bot")
_HELIUS_SYNC_COOLDOWN_UNTIL = 0.0
_HELIUS_SYNC_FAILURES = 0

WELCOME = (
    "Welcome to Pumpfun Bot! Track every buy on your token, see what's "
    "trending on Pump.fun, or get your coin promoted."
)
CA_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
SIG_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{80,90}$")


def extract_ca(text: str) -> str | None:
    """Return the first Solana-address-shaped token in a message."""
    for candidate in re.findall(r"[1-9A-HJ-NP-Za-km-z]{32,44}", text or ""):
        if CA_RE.fullmatch(candidate):
            return candidate
    return None

HELP_TEXT = (
    "❓ <b>Help</b>\n"
    "/start · main menu\n"
    "/track · track a token in a group\n"
    "/minbuy · set the minimum buy alert amount (group admins)\n"
    "/maxalerts · set the per-minute alert cap (group admins)\n"
    "/trending · see what's trending\n"
    "/promote · buy trending\n"
    "/mypromos · your promotions\n"
    "/support · contact the team"
)


def back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="menu")]])




def promotion_addons_keyboard(tier: str, selected: dict) -> InlineKeyboardMarkup:
    pin_label = "✅ One-hour pin selected" if selected.get("pin") else "📌 Add one-hour pin"
    url_label = "✅ Custom URL added" if selected.get("url") else "🌐 Add custom URL button"
    media_label = "✅ Image/GIF added" if selected.get("media") else "🖼️ Add your image/GIF"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(pin_label, callback_data="promo_addon_pin")],
        [InlineKeyboardButton(url_label, callback_data="promo_addon_url")],
        [InlineKeyboardButton(media_label, callback_data="promo_addon_media")],
        [InlineKeyboardButton("Continue", callback_data="promo_addon_continue")],
        [InlineKeyboardButton("Skip add-ons", callback_data="promo_addon_skip")],
        [InlineKeyboardButton("⬅️ Back", callback_data="promote_confirm")],
    ])


def exact_sol_lamports(amount: Decimal) -> int:
    scaled = amount * Decimal(1_000_000_000)
    if not amount.is_finite() or amount < 0 or scaled != scaled.to_integral_value():
        raise ValueError("SOL amount must have no more than 9 decimal places")
    return int(scaled)


def valid_promotion_url(value: str) -> bool:
    try:
        parsed = urlsplit(value.strip())
        host = (parsed.hostname or "").lower().rstrip(".")
        blocked = {
            "bit.ly", "t.co", "tinyurl.com", "goo.gl", "ow.ly",
            "is.gd", "cutt.ly", "shorturl.at", "rb.gy", "buff.ly",
        }
        try:
            address = ipaddress.ip_address(host)
            if not address.is_global:
                return False
        except ValueError:
            pass
        return (
            parsed.scheme == "https" and bool(host) and "." in host
            and host not in blocked and not host.endswith(".localhost")
            and not host.endswith(".local") and not host.endswith(".onion")
            and parsed.username is None and parsed.password is None
            and len(value.strip()) <= 500
        )
    except ValueError:
        return False


def main_keyboard(bot_username: str) -> InlineKeyboardMarkup:
    add_url = f"https://t.me/{bot_username}?startgroup=add"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Add to Group", url=add_url)],
        [
            InlineKeyboardButton("🎯 Track a Token", callback_data="track"),
            InlineKeyboardButton("🔥 Trending", callback_data="trending"),
        ],
        [
            InlineKeyboardButton("💎 Buy Trending", callback_data="promote"),
            InlineKeyboardButton("📋 My Promotions", callback_data="mypromos"),
        ],
        [InlineKeyboardButton("❓ Help", callback_data="help")],
    ])


async def show_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, *, edit: bool = False) -> None:
    text = WELCOME if not context.user_data.get("welcomed") else "Welcome back!\n\n" + WELCOME
    context.user_data["welcomed"] = True
    markup = main_keyboard(context.bot_data.get("bot_username", ""))
    if edit and update.callback_query:
        await update.callback_query.edit_message_text(text, reply_markup=markup)
    elif update.effective_message:
        await update.effective_message.reply_text(text, reply_markup=markup)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Telegram startgroup deep-link payloads and promotion prefill payloads are handled here.
    if context.args:
        payload = context.args[0]
        if payload.startswith("promote_"):
            context.user_data["pending_ca"] = payload.removeprefix("promote_")
            await update.effective_message.reply_text(
                f"Promotion requested for <code>{context.user_data['pending_ca']}</code>. "
                "Send /promote to continue.", parse_mode="HTML"
            )
            return
        if payload == "track":
            context.user_data["awaiting_ca"] = "track"
            await update.effective_message.reply_text(
                "🎯 <b>Track a Token</b>\nSend the Solana contract address (CA). I'll verify the token, show its market details, and ask you to confirm before enabling alerts.",
                parse_mode="HTML", reply_markup=back_keyboard(),
            )
            return
    await show_menu(update, context)


async def sync_webhook_safely(pool, reason: str) -> str | None:
    """Keep one shared Helius enhanced webhook aligned with active subscriptions.

    A quota/rate-limit response backs off exponentially instead of hammering
    the management API on every scheduled refresh.
    """
    if not os.getenv("HELIUS_API_KEY", "").strip():
        log.warning("Helius webhook sync skipped after %s: HELIUS_API_KEY is not configured", reason)
        return None
    global _HELIUS_SYNC_COOLDOWN_UNTIL, _HELIUS_SYNC_FAILURES
    now = time.monotonic()
    if now < _HELIUS_SYNC_COOLDOWN_UNTIL:
        return None
    try:
        result = await sync_helius_webhook(pool)
        _HELIUS_SYNC_FAILURES = 0
        _HELIUS_SYNC_COOLDOWN_UNTIL = 0.0
        log.info("Helius webhook synchronized after %s: %s", reason, result)
        return result
    except HeliusConfigError as exc:
        log.warning("Helius webhook is not configured: %s", exc)
    except Exception as exc:
        message = str(exc).lower()
        if "http 429" in message or "max usage" in message or "rate limit" in message:
            _HELIUS_SYNC_FAILURES = min(10, _HELIUS_SYNC_FAILURES + 1)
            delay = min(3600, 60 * (2 ** min(_HELIUS_SYNC_FAILURES - 1, 6)))
            _HELIUS_SYNC_COOLDOWN_UNTIL = now + delay
            log.warning(
                "Helius webhook API is rate-limited; next sync attempt in %s seconds",
                delay,
            )
        else:
            log.error("Helius webhook synchronization failed after %s: %s", reason, exc, exc_info=True)
    return None


async def sync_helius_webhook_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    await sync_webhook_safely(context.application.bot_data["db"], "scheduled refresh")


async def enable_group_tracking(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, title: str, user_id: int, mint: str
) -> None:
    pool = context.application.bot_data["db"]
    await save_group(pool, chat_id, title, user_id)
    await set_tracked_token(pool, chat_id, mint)
    await sync_webhook_safely(pool, "group tracking change")


async def track_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if chat and chat.type != "private":
        if not context.args:
            row = await get_group(context.application.bot_data["db"], chat.id)
            current = row["tracked_mint"] if row else None
            await update.effective_message.reply_text(
                f"Tracked token: <code>{current}</code>" if current else "Usage: /track <code>Solana token mint</code>",
                parse_mode="HTML"
            )
            return
        member = await context.bot.get_chat_member(chat.id, update.effective_user.id)
        if member.status not in ("administrator", "creator"):
            await update.effective_message.reply_text("Only group admins can configure token tracking.")
            return
        mint = context.args[0].strip()
        if not CA_RE.fullmatch(mint):
            await update.effective_message.reply_text("Invalid Solana mint address.")
            return
        try:
            token = await lookup_token(mint)
        except Exception:
            log.exception("Token lookup failed")
            await update.effective_message.reply_text("Token lookup is temporarily unavailable. Try again.")
            return
        if not token:
            await update.effective_message.reply_text("I couldn't find a traded Solana token for that address.")
            return
        pool = context.application.bot_data["db"]
        if await pool.fetchval("SELECT 1 FROM token_bans WHERE mint=$1", mint):
            await update.effective_message.reply_text("This token is blocked from tracking.")
            return
        row = await get_group(pool, chat.id)
        previous = row["tracked_mint"] if row else None
        if previous and previous != mint:
            context.chat_data["pending_track"] = {
                "mint": mint, "user_id": update.effective_user.id,
                "name": token["name"], "symbol": token["symbol"],
            }
            await update.effective_message.reply_text(
                f"⚠️ This group is already tracking <code>{previous}</code>.\n"
                f"Replace it with <b>{escape(str(token['name']))}</b> ({escape(str(token['symbol']))})?",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("Replace token", callback_data="track_confirm"),
                    InlineKeyboardButton("Cancel", callback_data="track_cancel"),
                ]]),
            )
            return
        await enable_group_tracking(
            context, chat.id, chat.title or str(chat.id), update.effective_user.id, mint
        )
        await update.effective_message.reply_text(
            f"Tracking enabled for <b>{escape(str(token['name']))}</b> ({escape(str(token['symbol']))})\nMint: <code>{escape(mint)}</code>",
            parse_mode="HTML", disable_web_page_preview=True
        )
        return
    context.user_data["awaiting_ca"] = "track"
    await update.effective_message.reply_text(
        "🎯 <b>Track a Token</b>\nSend me the Solana contract address and I'll check it first.",
        parse_mode="HTML", reply_markup=back_keyboard()
    )


async def promote_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data["awaiting_ca"] = "promote"
    await update.effective_message.reply_text(
        "💎 <b>Buy Trending</b>\nSend me the contract address of the coin you want promoted.",
        parse_mode="HTML", reply_markup=back_keyboard()
    )


async def stoptrack_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if not chat or chat.type == "private":
        await update.effective_message.reply_text("Use /stoptrack inside a group.")
        return
    member = await context.bot.get_chat_member(chat.id, update.effective_user.id)
    if member.status not in ("administrator", "creator"):
        await update.effective_message.reply_text("Only group admins can stop tracking.")
        return
    pool = context.application.bot_data["db"]
    await pool.execute(
        "UPDATE groups SET is_active=FALSE,tracked_mint=NULL WHERE chat_id=$1", chat.id
    )
    await sync_webhook_safely(pool, "group untrack")
    await update.effective_message.reply_text("Buy alerts are now stopped for this group.")


async def minbuy_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if not chat or chat.type == "private":
        await update.effective_message.reply_text("Use /minbuy inside a group.")
        return
    member = await context.bot.get_chat_member(chat.id, update.effective_user.id)
    if member.status not in ("administrator", "creator"):
        await update.effective_message.reply_text("Only group admins can change the minimum buy.")
        return
    if len(context.args) != 1:
        row = await get_group(context.application.bot_data["db"], chat.id)
        current = row["min_buy_sol"] if row else Decimal("0.1")
        await update.effective_message.reply_text(f"Current minimum buy: {current} SOL\nUsage: /minbuy 0.25")
        return
    try:
        amount = Decimal(context.args[0])
    except InvalidOperation:
        amount = Decimal("-1")
    if not amount.is_finite() or amount < 0 or amount > 1000:
        await update.effective_message.reply_text("Enter a valid amount from 0 to 1000 SOL.")
        return
    pool = context.application.bot_data["db"]
    row = await get_group(pool, chat.id)
    if not row:
        await update.effective_message.reply_text("Set a tracked token with /track first.")
        return
    await pool.execute(
        "UPDATE groups SET min_buy_sol=$2 WHERE chat_id=$1",
        chat.id, amount,
    )
    await update.effective_message.reply_text(f"Minimum buy alert set to {amount} SOL.")


def settings_keyboard(row) -> InlineKeyboardMarkup:
    min_buy = Decimal(str(row["min_buy_sol"] or "0.1"))
    whale = Decimal(str(row["whale_threshold_sol"] or "5"))
    emoji = str(row["buy_emoji"] or "🟢")
    tips = bool(row["promotion_tips"])
    promote = bool(row["promote_button"])
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"Minimum buy · {min_buy:g} SOL", callback_data="settings:min_menu")],
        [InlineKeyboardButton(f"Whale threshold · {whale:g} SOL", callback_data="settings:whale_menu")],
        [InlineKeyboardButton(f"Buy emoji · {emoji}", callback_data="settings:emoji_menu")],
        [InlineKeyboardButton(f"Promotion tips · {'ON' if tips else 'OFF'}", callback_data=f"settings:promotion_tips:{int(not tips)}")],
        [InlineKeyboardButton(f"Promote button · {'ON' if promote else 'OFF'}", callback_data=f"settings:promote_button:{int(not promote)}")],
        [InlineKeyboardButton(f"Alert cap · {row['max_alerts_per_minute']}/min", callback_data="settings:rate_menu")],
    ])


async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if not chat or chat.type == "private":
        await update.effective_message.reply_text("Use /settings inside the group you want to configure.")
        return
    member = await context.bot.get_chat_member(chat.id, update.effective_user.id)
    if member.status not in ("administrator", "creator"):
        await update.effective_message.reply_text("Only group admins can change buy-bot settings.")
        return
    pool = context.application.bot_data["db"]
    row = await get_group(pool, chat.id)
    if not row:
        await save_group(pool, chat.id, chat.title or str(chat.id), update.effective_user.id)
        row = await get_group(pool, chat.id)
    await update.effective_message.reply_text(
        "⚙️ <b>Buy Bot Settings</b>\nChanges apply to this group only.",
        parse_mode="HTML", reply_markup=settings_keyboard(row),
    )


async def maxalerts_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if not chat or chat.type == "private":
        await update.effective_message.reply_text("Use /maxalerts inside a group.")
        return
    member = await context.bot.get_chat_member(chat.id, update.effective_user.id)
    if member.status not in ("administrator", "creator"):
        await update.effective_message.reply_text("Only group admins can change the alert rate limit.")
        return
    pool = context.application.bot_data["db"]
    row = await get_group(pool, chat.id)
    if not row:
        await update.effective_message.reply_text("Set a tracked token with /track first.")
        return
    if len(context.args) != 1:
        current = row["max_alerts_per_minute"]
        await update.effective_message.reply_text(
            f"Current cap: {current} alerts/minute.\n"
            "Usage: /maxalerts 20 (0 disables alerts; max 120)."
        )
        return
    try:
        limit = int(context.args[0])
    except ValueError:
        limit = -1
    if limit < 0 or limit > 120:
        await update.effective_message.reply_text("Enter a whole number from 0 to 120.")
        return
    await pool.execute(
        "UPDATE groups SET max_alerts_per_minute=$2 WHERE chat_id=$1",
        chat.id, limit,
    )
    await update.effective_message.reply_text(
        "Buy alerts disabled by rate limit." if limit == 0
        else f"Alert cap set to {limit} per minute."
    )


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if not chat or chat.type == "private":
        await update.effective_message.reply_text("Use /status inside a group.")
        return
    row = await get_group(context.application.bot_data["db"], chat.id)
    if not row or not row["tracked_mint"]:
        await update.effective_message.reply_text("No token is currently being tracked.")
        return
    await update.effective_message.reply_text(
        f"Tracked mint: <code>{row['tracked_mint']}</code>", parse_mode="HTML"
    )


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if not chat or chat.type == "private":
        await update.effective_message.reply_text("Use /stats inside a group.")
        return
    pool = context.application.bot_data["db"]
    row = await get_group(pool, chat.id)
    if not row or not row["tracked_mint"]:
        await update.effective_message.reply_text("This group is not tracking a token yet. Use /track or the DM setup.")
        return
    sent = await pool.fetchval(
        """SELECT COUNT(*) FROM buy_alert_deliveries
           WHERE chat_id=$1 AND status='sent' AND sent_at > NOW()-INTERVAL '24 hours'""",
        chat.id,
    ) or 0
    mint = escape(str(row["tracked_mint"]))
    await update.effective_message.reply_text(
        "📊 <b>Group Buy Bot Stats</b>\n"
        f"Tracked token: <code>{mint}</code>\n"
        f"Minimum buy: {row['min_buy_sol']} SOL\n"
        f"Alerts delivered (24h): {int(sent)}\n"
        f"Alert cap: {row['max_alerts_per_minute']}/min",
        parse_mode="HTML",
    )


async def render_trending(
    context: ContextTypes.DEFAULT_TYPE, *, include_paid: bool = False,
) -> str:
    pool = context.application.bot_data["db"]
    rows = await get_organic_leaderboard(pool, 10)
    lines = ["🔥 <b>Organic Pump.fun Trending</b>", "<i>Ranked by market activity; paid placements are excluded.</i>"]
    if not rows:
        lines.append("No qualifying market data yet. Try again shortly.")
    for index, row in enumerate(rows, 1):
        name = escape(str(row["name"] or row["symbol"] or "Unknown"))
        symbol = escape(str(row["symbol"] or "TOKEN"))
        volume = float(row["volume_1h"] or 0)
        liquidity = float(row["liquidity_usd"] or 0)
        mint = escape(str(row["mint"]))
        dex_url = row["dex_url"] or ""
        market_link = (
            f'<a href="{escape(str(dex_url), quote=True)}">Chart</a> · '
            if str(dex_url).startswith("https://dexscreener.com/solana/")
            else ""
        )
        lines.append(
            f"\n<b>{index}. {name} ({symbol})</b>\n"
            f"1h vol: ${volume:,.0f} · Liquidity: ${liquidity:,.0f}\n"
            f"Buys/sells (5m): {row['buys_5m']}/{row['sells_5m']}\n"
            f"Observed buyer wallets (5m): {row['unique_buyers_5m']} "
            f"({row['observed_buys_5m']} observed buys)\n"
            f"Top-wallet share: {float(row['top_buyer_share_5m'] or 0):.0%}\n"
            f"{market_link}<code>{mint}</code>"
        )
    if include_paid:
        paid = await pool.fetch(
            """SELECT p.mint,p.tier,o.duration_hours,p.ends_at
               FROM promotions p JOIN orders o ON o.id=p.order_id
               WHERE p.status='live' AND p.ends_at>NOW()
               ORDER BY CASE p.tier WHEN 'premium' THEN 0 WHEN 'boost' THEN 1 ELSE 2 END,
                        p.created_at DESC
               LIMIT 10"""
        )
        lines.extend(["", "💎 <b>Paid Promotions</b>", "<i>Sponsored placements, separate from organic ranking.</i>"])
        if not paid:
            lines.append("No paid promotions are live right now.")
        for item in paid:
            try:
                token = await lookup_token(str(item["mint"]))
            except Exception:
                log.exception("Could not load paid trending token %s", item["mint"])
                token = None
            name = escape(str((token or {}).get("name") or "Unknown"))
            symbol = escape(str((token or {}).get("symbol") or "TOKEN"))
            mint = escape(str(item["mint"]))
            tier = escape(str(item["tier"]).title())
            chart = str((token or {}).get("url") or "")
            chart_link = (
                f'<a href="{escape(chart, quote=True)}">Chart</a> · '
                if chart.startswith("https://dexscreener.com/solana/") else ""
            )
            lines.append(
                f"\n💎 <b>{name} ({symbol})</b> · {tier} · {item['duration_hours']}h\n"
                f"{chart_link}<code>{mint}</code>"
            )
    return "\n".join(lines)


async def refresh_trending_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        count = await collect_organic_trending(context.application.bot_data["db"])
        if count:
            log.info("Updated %d organic trending token snapshots", count)
    except Exception:
        log.exception("Organic trending refresh failed")


async def trending_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await collect_organic_trending(context.application.bot_data["db"])
        message = await render_trending(context, include_paid=bool(update.effective_chat and update.effective_chat.type == "private"))
    except Exception:
        log.exception("Could not load organic trending")
        message = "🔥 <b>Organic Pump.fun Trending</b>\nMarket data is temporarily unavailable."
    await update.effective_message.reply_text(
        message, parse_mode="HTML", reply_markup=back_keyboard(), disable_web_page_preview=True
    )

async def render_user_promotions(pool, user_id: int) -> str:
    rows = await pool.fetch(
        """SELECT o.id,o.mint,o.tier,o.duration_hours,o.amount_lamports,o.paid_lamports,
                  o.wallet_address,o.status,o.expires_at,o.created_at,
                  p.status AS promotion_status,p.starts_at,p.ends_at
           FROM orders o LEFT JOIN promotions p
             ON p.order_id=o.id OR (
               p.id=o.extension_of_promotion_id
               AND NOT EXISTS(SELECT 1 FROM promotions p2 WHERE p2.order_id=o.id)
             )
           WHERE o.user_id=$1 ORDER BY o.created_at DESC LIMIT 10""",
        user_id,
    )
    if not rows:
        return "📋 <b>My Promotions</b>\nNo promotion orders yet."
    lines = ["📋 <b>My Promotions</b>"]
    for row in rows:
        mint = escape(str(row["mint"]))
        tier = escape(str(row["tier"]).title())
        status = escape(str(row["promotion_status"] or row["status"]).replace("_", " ").title())
        paid = int(row["paid_lamports"] or 0) / 1_000_000_000
        due = int(row["amount_lamports"]) / 1_000_000_000
        lines.append(
            f"\n<b>{tier}</b> · {status}\n"
            f"CA: <code>{mint}</code>\n"
            f"Duration: {row['duration_hours']}h · Paid: {paid:.4f}/{due:.4f} SOL"
        )
        if row["status"] in ("awaiting_payment", "underpaid"):
            lines.append(f"\nDeposit: <code>{escape(str(row['wallet_address']))}</code>")
            lines.append(f"\nPayment deadline: {row['expires_at'].strftime('%Y-%m-%d %H:%M UTC')}")
        if row["status"] == "overpaid":
            lines.append("\nOverpayment is held for manual review; contact support.")
        if row["ends_at"]:
            lines.append(f"\nEnds: {row['ends_at'].strftime('%Y-%m-%d %H:%M UTC')}")
        elif row["status"] == "awaiting_payment":
            lines.append(f"\nPayment window closes: {row['expires_at'].strftime('%Y-%m-%d %H:%M UTC')}")
    return "\n".join(lines)


async def mypromos_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = await render_user_promotions(
        context.application.bot_data["db"], update.effective_user.id
    )
    await update.effective_message.reply_text(
        message, parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("💎 Buy Trending", callback_data="promote")],
            [InlineKeyboardButton("⬅️ Back", callback_data="menu")],
        ]),
    )


def is_owner(user_id: int | None) -> bool:
    configured = os.getenv("OWNER_TELEGRAM_ID", "").strip()
    return bool(configured and user_id is not None and str(user_id) == configured)


def admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Overview", callback_data="admin_overview"),
         InlineKeyboardButton("🧾 Recent orders", callback_data="admin_orders")],
        [InlineKeyboardButton("👥 Groups", callback_data="admin_groups")],
        [InlineKeyboardButton("⚠️ Manual review", callback_data="admin_review")],
        [InlineKeyboardButton("⬅️ Back", callback_data="menu")],
    ])


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update.effective_user.id):
        await update.effective_message.reply_text("Not authorized.")
        return
    await update.effective_message.reply_text(
        "🛠 <b>Owner panel</b>\nUse the controls below. Price and slot settings are stored in PostgreSQL.",
        parse_mode="HTML", reply_markup=admin_keyboard(),
    )


async def admin_overview(pool) -> str:
    groups = await pool.fetchval("SELECT COUNT(*) FROM groups WHERE is_active=TRUE") or 0
    orders = await pool.fetchval("SELECT COUNT(*) FROM orders") or 0
    pending = await pool.fetchval("SELECT COUNT(*) FROM orders WHERE status IN ('awaiting_payment','underpaid')") or 0
    review = await pool.fetchval(
        """SELECT COUNT(*) FROM orders
           WHERE status IN ('overpaid','late_payment_review')
              OR (status='expired' AND paid_lamports > 0)
              OR EXISTS(SELECT 1 FROM payments p
                        WHERE p.order_id=orders.id AND p.status='late')"""
    ) or 0
    promo_review = await pool.fetchval(
        "SELECT COUNT(*) FROM promotions WHERE status IN ('payment_review','publish_uncertain','rejected')"
    ) or 0
    live = await pool.fetchval("SELECT COUNT(*) FROM promotions WHERE status='live'") or 0
    paid = await pool.fetchval("SELECT COALESCE(SUM(lamports),0) FROM payments WHERE status='confirmed'") or 0
    refunded = await pool.fetchval("SELECT COALESCE(SUM(lamports),0) FROM refunds") or 0
    return (
        "📊 <b>Owner overview</b>\n"
        f"Active tracked groups: {groups}\n"
        f"Orders: {orders} · Awaiting payment: {pending} · Payment reviews: {review}\n"
        f"Promotion manual reviews (incl. rejected): {promo_review}\n"
        f"Live promotions: {live}\n"
        f"Confirmed payments: {int(paid) / 1_000_000_000:.4f} SOL\n"
        f"Verified refunds: {int(refunded) / 1_000_000_000:.4f} SOL"
    )


async def admin_orders(pool) -> str:
    rows = await pool.fetch(
        """SELECT id,mint,tier,status,amount_lamports,paid_lamports,wallet_address,created_at
           FROM orders ORDER BY created_at DESC LIMIT 10"""
    )
    if not rows:
        return "🧾 <b>Recent orders</b>\nNo orders have been created."
    lines = ["🧾 <b>Recent orders</b>"]
    for row in rows:
        lines.append(
            f"\n<code>{str(row['id'])[:8]}</code> · {escape(str(row['tier']))} · "
            f"{escape(str(row['status']))}\nCA: <code>{escape(str(row['mint']))}</code>\n"
            f"Paid: {int(row['paid_lamports']) / 1_000_000_000:.4f}/"
            f"{int(row['amount_lamports']) / 1_000_000_000:.4f} SOL\n"
            f"Deposit: <code>{escape(str(row['wallet_address']))}</code>"
        )
    return "\n".join(lines)


async def admin_review(pool) -> str:
    orders = await pool.fetch(
        """SELECT o.id,o.user_id,o.mint,o.status,o.paid_lamports,o.amount_lamports,
                  (SELECT COUNT(*) FROM payments p
                   WHERE p.order_id=o.id AND p.status='late') AS late_payments
           FROM orders o
           WHERE o.status IN ('overpaid','late_payment_review')
              OR (o.status='expired' AND o.paid_lamports > 0)
              OR EXISTS(SELECT 1 FROM payments p WHERE p.order_id=o.id AND p.status='late')
           ORDER BY o.updated_at DESC LIMIT 20"""
    )
    promotions = await pool.fetch(
        """SELECT p.id,p.mint,p.status,o.user_id
           FROM promotions p JOIN orders o ON o.id=p.order_id
           WHERE p.status IN ('payment_review','publish_uncertain','rejected')
           ORDER BY p.updated_at DESC LIMIT 10"""
    )
    lines = ["⚠️ <b>Manual review queue</b>"]
    if not orders and not promotions:
        return "⚠️ <b>Manual review queue</b>\nNo items need review."
    for row in orders:
        lines.append(
            f"\nOrder <code>{row['id']}</code> · {escape(str(row['status']))}\n"
            f"CA: <code>{escape(str(row['mint']))}</code>\n"
            f"Paid: {int(row['paid_lamports']) / 1_000_000_000:.4f}/"
            f"{int(row['amount_lamports']) / 1_000_000_000:.4f} SOL · "
            f"Late transfers: {row['late_payments']} · User: <code>{row['user_id']}</code>\n"
            f"Inspect: /order {row['id']}"
        )
    for row in promotions:
        lines.append(
            f"\nPromotion <code>{row['id']}</code> · {escape(str(row['status']))}\n"
            f"CA: <code>{escape(str(row['mint']))}</code> · User: <code>{row['user_id']}</code>"
        )
    return "\n".join(lines)


async def order_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner-only read-only order inspection, including every recorded chain signature."""
    if not is_owner(update.effective_user.id):
        await update.effective_message.reply_text("Not authorized.")
        return
    if len(context.args) != 1:
        await update.effective_message.reply_text("Usage: /order <order UUID>")
        return
    try:
        order_id = str(UUID(context.args[0]))
    except ValueError:
        await update.effective_message.reply_text("Enter a valid order UUID.")
        return
    pool = context.application.bot_data["db"]
    order = await pool.fetchrow(
        """SELECT id,user_id,mint,tier,duration_hours,status,amount_lamports,
                  paid_lamports,wallet_address,expires_at,created_at
           FROM orders WHERE id=$1""",
        order_id,
    )
    if not order:
        await update.effective_message.reply_text("Order not found.")
        return
    payments = await pool.fetch(
        """SELECT signature,lamports,status,block_time
           FROM payments WHERE order_id=$1 ORDER BY observed_at ASC LIMIT 30""",
        order["id"],
    )
    due = int(order["amount_lamports"]) / 1_000_000_000
    paid = int(order["paid_lamports"] or 0) / 1_000_000_000
    refunded_lamports = await pool.fetchval(
        "SELECT COALESCE(SUM(lamports),0) FROM refunds WHERE order_id=$1", order["id"]
    )
    refunded = int(refunded_lamports or 0) / 1_000_000_000
    lines = [
        "🧾 <b>Order inspection</b>",
        f"ID: <code>{order['id']}</code>",
        f"User: <code>{order['user_id']}</code>",
        f"Mint: <code>{escape(str(order['mint']))}</code>",
        f"Tier: {escape(str(order['tier']))} · {order['duration_hours']}h",
        f"Status: <b>{escape(str(order['status']))}</b>",
        f"Received: {paid:.9f}/{due:.9f} SOL",
        f"Verified refunded: {refunded:.9f} SOL",
        f"Deposit wallet: <code>{escape(str(order['wallet_address']))}</code>",
        f"Deadline: {order['expires_at'].strftime('%Y-%m-%d %H:%M UTC')}",
        "\n<b>Recorded transfers</b>",
    ]
    for payment in payments:
        signature = str(payment["signature"])
        amount = int(payment["lamports"]) / 1_000_000_000
        lines.append(
            f"\n{amount:.9f} SOL · {escape(str(payment['status']))}\n"
            f'<a href="https://solscan.io/tx/{escape(signature, quote=True)}">View transaction</a>'
        )
    if not payments:
        lines.append("\nNo transfers recorded.")
    await update.effective_message.reply_text(
        "\n".join(lines), parse_mode="HTML", disable_web_page_preview=True
    )


async def admin_groups(pool) -> str:
    rows = await pool.fetch(
        """SELECT chat_id,title,tracked_mint,min_buy_sol,max_alerts_per_minute
           FROM groups WHERE is_active=TRUE ORDER BY created_at DESC LIMIT 20"""
    )
    if not rows:
        return "👥 <b>Tracked groups</b>\nNo active groups."
    lines = ["👥 <b>Active tracked groups</b>"]
    for row in rows:
        lines.append(
            f"\n<b>{escape(str(row['title']))}</b> (<code>{row['chat_id']}</code>)\n"
            f"Mint: <code>{escape(str(row['tracked_mint'] or ''))}</code>\n"
            f"Min buy: {row['min_buy_sol']} SOL · Cap: {row['max_alerts_per_minute']}/min"
        )
    return "\n".join(lines)


async def price_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update.effective_user.id):
        await update.effective_message.reply_text("Not authorized.")
        return
    if len(context.args) not in {2, 3} or context.args[0].lower() not in {"starter", "boost", "premium"}:
        await update.effective_message.reply_text("Usage: /price <tier> [3|6|12|24] <SOL>")
        return
    tier = context.args[0].lower()
    duration = None
    amount_text = context.args[1]
    if len(context.args) == 3:
        try:
            duration = int(context.args[1])
        except ValueError:
            duration = -1
        if duration not in {3, 6, 12, 24}:
            await update.effective_message.reply_text("Duration must be 3, 6, 12 or 24 hours.")
            return
        amount_text = context.args[2]
    try:
        amount = Decimal(amount_text)
    except InvalidOperation:
        amount = Decimal("-1")
    if not amount.is_finite() or amount <= 0 or amount > 100000:
        await update.effective_message.reply_text("Price must be greater than 0 and at most 100000 SOL.")
        return
    price_key = f"promo_price_{tier}_{duration}h" if duration else f"promo_price_{tier}"
    pool = context.application.bot_data["db"]
    await pool.execute(
        """INSERT INTO app_settings(key,value) VALUES($1,$2)
           ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()""",
        price_key, str(amount),
    )
    await pool.execute(
        """INSERT INTO admin_audit_log(actor_user_id,action,target,details)
           VALUES($1,'set_promo_price',$2,jsonb_build_object('sol',$3,'duration_hours',$4))""",
        update.effective_user.id, price_key, str(amount), duration,
    )
    label = f"{tier.title()} {duration}h" if duration else tier.title()
    await update.effective_message.reply_text(f"{label} price saved: {amount} SOL.")

async def addonprice_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update.effective_user.id):
        await update.effective_message.reply_text("Not authorized.")
        return
    if len(context.args) != 2 or context.args[0].lower() not in {"pin", "url", "media"}:
        await update.effective_message.reply_text(
            "Usage: /addonprice <pin|url|media> <SOL> (use 0 to disable)"
        )
        return
    addon_name = context.args[0].lower()
    try:
        amount = Decimal(context.args[1])
    except InvalidOperation:
        amount = Decimal("-1")
    if not amount.is_finite() or amount < 0 or amount > Decimal("100000"):
        await update.effective_message.reply_text("Add-on price must be between 0 and 100000 SOL.")
        return
    keys = {
        "pin": "promo_addon_pin_1h",
        "url": "promo_addon_custom_url",
        "media": "promo_addon_media",
    }
    key = keys[addon_name]
    pool = context.application.bot_data["db"]
    await pool.execute(
        """INSERT INTO app_settings(key,value) VALUES($1,$2)
           ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()""",
        key, str(amount),
    )
    await pool.execute(
        """INSERT INTO admin_audit_log(actor_user_id,action,target,details)
           VALUES($1,'set_promo_addon_price',$2,jsonb_build_object('sol',$3))""",
        update.effective_user.id, key, str(amount),
    )
    await update.effective_message.reply_text(f"{addon_name.title()} add-on price saved: {amount} SOL.")


async def minliquidity_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update.effective_user.id):
        await update.effective_message.reply_text("Not authorized.")
        return
    if len(context.args) != 1:
        current = await configured_min_liquidity(context.application.bot_data["db"])
        await update.effective_message.reply_text(f"Current minimum liquidity: ${current:,.0f}. Usage: /minliquidity 5000")
        return
    try:
        amount = Decimal(context.args[0])
    except InvalidOperation:
        amount = Decimal("-1")
    if not amount.is_finite() or amount < 0 or amount > Decimal("100000000000"):
        await update.effective_message.reply_text("Enter a valid USD liquidity minimum.")
        return
    pool = context.application.bot_data["db"]
    await pool.execute(
        """INSERT INTO app_settings(key,value) VALUES('promo_min_liquidity_usd',$1)
           ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()""",
        str(amount),
    )
    await update.effective_message.reply_text(f"Promotion minimum liquidity saved: ${amount:,.0f}.")


async def slots_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update.effective_user.id):
        await update.effective_message.reply_text("Not authorized.")
        return
    if len(context.args) != 2 or context.args[0].lower() not in {"starter", "boost", "premium"}:
        await update.effective_message.reply_text("Usage: /slots <starter|boost|premium> <count>")
        return
    try:
        count = int(context.args[1])
    except ValueError:
        count = -1
    if count < 0 or count > 1000:
        await update.effective_message.reply_text("Slot count must be from 0 to 1000.")
        return
    tier = context.args[0].lower()
    pool = context.application.bot_data["db"]
    await pool.execute(
        """INSERT INTO app_settings(key,value) VALUES($1,$2)
           ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()""",
        f"promo_slots_{tier}", str(count),
    )
    await pool.execute(
        """INSERT INTO admin_audit_log(actor_user_id,action,target,details)
           VALUES($1,'set_promo_slots',$2,jsonb_build_object('count',$3))""",
        update.effective_user.id, tier, count,
    )
    await update.effective_message.reply_text(f"{tier.title()} slot limit saved: {count}.")


async def ban_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update.effective_user.id):
        await update.effective_message.reply_text("Not authorized.")
        return
    if not context.args or not CA_RE.fullmatch(context.args[0]):
        await update.effective_message.reply_text("Usage: /ban <Solana mint> [reason]")
        return
    mint = context.args[0]
    reason = " ".join(context.args[1:])[:500]
    pool = context.application.bot_data["db"]
    await pool.execute(
        """INSERT INTO token_bans(mint,reason,created_by) VALUES($1,$2,$3)
           ON CONFLICT(mint) DO UPDATE SET reason=EXCLUDED.reason,created_by=EXCLUDED.created_by""",
        mint, reason, update.effective_user.id,
    )
    await pool.execute("UPDATE groups SET is_active=FALSE WHERE tracked_mint=$1", mint)
    affected_promos = await pool.fetch(
        """UPDATE promotions p SET
               status=CASE WHEN p.status='live' THEN 'removed' ELSE 'rejected' END,
               last_error='Token is owner-banned',updated_at=NOW()
           FROM orders o
           WHERE o.id=p.order_id AND p.mint=$1 AND p.status IN ('queued','live')
           RETURNING p.status,p.channel_message_id,o.user_id""",
        mint,
    )
    channel_id = os.getenv("TRENDING_CHANNEL_ID", "").strip()
    for promo in affected_promos:
        if promo["status"] == "removed" and channel_id and promo["channel_message_id"]:
            try:
                await context.bot.edit_message_text(
                    chat_id=channel_id, message_id=promo["channel_message_id"],
                    text="⚪ <b>SPONSORED PROMOTION REMOVED</b>",
                    parse_mode="HTML", reply_markup=None, disable_web_page_preview=True,
                )
            except Exception:
                log.exception("Could not remove banned token promotion from channel")
        try:
            await context.bot.send_message(
                chat_id=promo["user_id"],
                text="Your paid promotion was stopped because the token was blocked by the owner. Please contact support for manual resolution.",
            )
        except Exception:
            log.exception("Could not notify user about banned promotion")
    await pool.execute(
        """INSERT INTO admin_audit_log(actor_user_id,action,target,details)
           VALUES($1,'ban_token',$2,jsonb_build_object('reason',$3))""",
        update.effective_user.id, mint, reason,
    )


async def unban_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update.effective_user.id):
        await update.effective_message.reply_text("Not authorized.")
        return
    if len(context.args) != 1 or not CA_RE.fullmatch(context.args[0]):
        await update.effective_message.reply_text("Usage: /unban <Solana mint>")
        return
    pool = context.application.bot_data["db"]
    await pool.execute("DELETE FROM token_bans WHERE mint=$1", context.args[0])
    await pool.execute(
        """INSERT INTO admin_audit_log(actor_user_id,action,target)
           VALUES($1,'unban_token',$2)""",
        update.effective_user.id, context.args[0],
    )
    await update.effective_message.reply_text("Token ban removed. Group admins can resume tracking with /track.")


async def refundrecord_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Record a refund only after verifying its finalized treasury transfer on-chain."""
    if not is_owner(update.effective_user.id):
        await update.effective_message.reply_text("Not authorized.")
        return
    if len(context.args) != 4:
        await update.effective_message.reply_text(
            "Usage: /refundrecord <order-uuid> <recipient-wallet> <amount-SOL> <transaction-signature>"
        )
        return
    try:
        order_id = str(UUID(context.args[0]))
    except ValueError:
        await update.effective_message.reply_text("Enter a valid order UUID.")
        return
    recipient, amount_text, signature = context.args[1:]
    if not CA_RE.fullmatch(recipient) or not SIG_RE.fullmatch(signature):
        await update.effective_message.reply_text("Recipient wallet or transaction signature is invalid.")
        return
    try:
        amount_lamports = sol_to_lamports(Decimal(amount_text))
    except Exception:
        await update.effective_message.reply_text("Enter a positive SOL amount with at most 9 decimal places.")
        return
    treasury = os.getenv("MAIN_WALLET_ADDRESS", "").strip()
    client = context.application.bot_data.get("payment_http")
    if not treasury or not CA_RE.fullmatch(treasury) or not client:
        await update.effective_message.reply_text("Treasury wallet or Solana RPC is not configured.")
        return
    pool = context.application.bot_data["db"]
    order = await pool.fetchrow(
        "SELECT id,user_id,paid_lamports FROM orders WHERE id=$1", order_id
    )
    if not order:
        await update.effective_message.reply_text("Order not found.")
        return
    try:
        block_time = await verify_finalized_refund(
            client, signature, treasury, recipient, amount_lamports
        )
    except Exception:
        log.exception("Could not verify refund signature %s", signature)
        await update.effective_message.reply_text("Solana RPC verification failed. Retry later.")
        return
    if block_time is None:
        await update.effective_message.reply_text(
            "Refund not recorded: the finalized transaction does not prove the exact recipient credit and treasury debit."
        )
        return
    async with pool.acquire() as conn:
        async with conn.transaction():
            # Lock the order while checking the cumulative refund ceiling.
            current = await conn.fetchrow(
                "SELECT id FROM orders WHERE id=$1 FOR UPDATE", order["id"]
            )
            if not current:
                await update.effective_message.reply_text("Order not found.")
                return
            refundable = await conn.fetchval(
                """SELECT COALESCE(SUM(lamports),0) FROM payments
                   WHERE order_id=$1 AND status IN ('confirmed','late')""",
                order["id"],
            )
            already_refunded = await conn.fetchval(
                "SELECT COALESCE(SUM(lamports),0) FROM refunds WHERE order_id=$1",
                order["id"],
            )
            if int(already_refunded or 0) + amount_lamports > int(refundable or 0):
                await update.effective_message.reply_text(
                    "Refund exceeds the order's recorded finalized receipts."
                )
                return
            inserted = await conn.fetchval(
                """INSERT INTO refunds(signature,order_id,recipient,lamports,block_time,created_by)
                   VALUES($1,$2,$3,$4,$5,$6)
                   ON CONFLICT(signature) DO NOTHING RETURNING TRUE""",
                signature, order["id"], recipient, amount_lamports, block_time,
                update.effective_user.id,
            )
            if not inserted:
                await update.effective_message.reply_text("This refund transaction is already recorded.")
                return
            await conn.execute(
                """INSERT INTO admin_audit_log(actor_user_id,action,target,details)
                   VALUES($1,'record_verified_refund',$2,
                          jsonb_build_object('lamports',$3,'recipient',$4,'signature',$5))""",
                update.effective_user.id, order_id, amount_lamports, recipient, signature,
            )
    await update.effective_message.reply_text(
        f"✅ Verified refund recorded: {Decimal(amount_lamports) / Decimal(1_000_000_000):.9f} SOL\n"
        f"Recipient: <code>{escape(recipient)}</code>\n"
        f'<a href="https://solscan.io/tx/{escape(signature, quote=True)}">View finalized transaction</a>',
        parse_mode="HTML", disable_web_page_preview=True,
    )


async def promoremove_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update.effective_user.id):
        await update.effective_message.reply_text("Not authorized.")
        return
    if len(context.args) != 1:
        await update.effective_message.reply_text("Usage: /promoremove <promotion UUID>")
        return
    try:
        promotion_id = str(UUID(context.args[0]))
    except ValueError:
        await update.effective_message.reply_text("Enter a valid promotion UUID.")
        return
    pool = context.application.bot_data["db"]
    row = await pool.fetchrow(
        "UPDATE promotions SET status='removed',updated_at=NOW() WHERE id=$1::uuid RETURNING id,mint,channel_message_id",
        promotion_id,
    )
    if not row:
        await update.effective_message.reply_text("Promotion not found.")
        return
    await pool.execute(
        """INSERT INTO admin_audit_log(actor_user_id,action,target)
           VALUES($1,'remove_promotion',$2)""",
        update.effective_user.id, str(row["id"]),
    )
    channel_id = os.getenv("TRENDING_CHANNEL_ID", "").strip()
    if channel_id and row["channel_message_id"]:
        try:
            await context.bot.edit_message_text(
                chat_id=channel_id, message_id=row["channel_message_id"],
                text="⚪ <b>SPONSORED PROMOTION REMOVED</b>",
                parse_mode="HTML", reply_markup=None, disable_web_page_preview=True,
            )
        except Exception:
            log.exception("Could not edit removed promotion message %s", row["id"])
    await update.effective_message.reply_text(
        f"Promotion removed for <code>{escape(str(row['mint']))}</code>.",
        parse_mode="HTML",
    )


async def support_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    support = os.getenv("SUPPORT_USERNAME", "").strip().lstrip("@")
    msg = f"Contact @{support} for support." if support else "Support contact has not been configured yet."
    await update.effective_message.reply_text(msg, reply_markup=back_keyboard())


async def text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat:
        return
    text = (message.text or "").strip()

    # A CA sent as a reply to the bot's Track a Token prompt in a group
    # should configure tracking directly; /track is not required.
    if chat.type != "private":
        replied = message.reply_to_message
        if not replied or not replied.from_user or not replied.from_user.is_bot:
            return
        prompt = (replied.text or replied.caption or "").lower()
        if "track a token" not in prompt and "send me the solana contract address" not in prompt:
            return
        mint = extract_ca(text)
        if not mint:
            await message.reply_text("Please reply to the Track a Token message with a valid Solana contract address.")
            return
        member = await context.bot.get_chat_member(chat.id, update.effective_user.id)
        if member.status not in ("administrator", "creator"):
            await message.reply_text("Only group admins can configure token tracking.")
            return
        try:
            token = await lookup_token(mint)
        except Exception:
            log.exception("Token lookup failed for replied-to group CA")
            await message.reply_text("Token lookup is temporarily unavailable. Please try again.")
            return
        if not token:
            await message.reply_text("I couldn't find an active Solana trading pair for that address.")
            return
        pool = context.application.bot_data["db"]
        if await pool.fetchval("SELECT 1 FROM token_bans WHERE mint=$1", mint):
            await message.reply_text("This token is blocked from tracking.")
            return
        row = await get_group(pool, chat.id)
        previous = row["tracked_mint"] if row else None
        if previous and previous != mint:
            context.chat_data["pending_track"] = {
                "mint": mint, "user_id": update.effective_user.id,
                "name": token["name"], "symbol": token["symbol"],
            }
            await message.reply_text(
                f"⚠️ This group is already tracking <code>{escape(str(previous))}</code>.\n"
                f"Replace it with <b>{escape(str(token['name']))}</b> ({escape(str(token['symbol']))})?",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("Replace token", callback_data="track_confirm"),
                    InlineKeyboardButton("Cancel", callback_data="track_cancel"),
                ]]),
            )
            return
        await enable_group_tracking(
            context, chat.id, chat.title or str(chat.id), update.effective_user.id, mint
        )
        await message.reply_text(
            f"✅ Tracking enabled for <b>{escape(str(token['name']))}</b> "
            f"({escape(str(token['symbol']))})\nMint: <code>{escape(mint)}</code>",
            parse_mode="HTML", disable_web_page_preview=True,
        )
        return

    if context.user_data.get("awaiting_promo_url"):
        context.user_data.pop("awaiting_promo_url", None)
        if not valid_promotion_url(text):
            await message.reply_text(
                "Please send a full HTTPS website URL. Shortened links and unsafe URLs aren't accepted."
            )
            context.user_data["awaiting_promo_url"] = True
            return
        context.user_data["promo_addon_values"]["custom_url"] = text
        await message.reply_text(
            "✅ Website URL saved. Return to the add-ons screen to continue.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("Back to add-ons", callback_data="promo_addon_back")]
            ]),
        )
        return

    if context.user_data.get("awaiting_promo_media"):
        await message.reply_text("Please upload an image or GIF using the attachment button.")
        return

    action = context.user_data.get("awaiting_ca")
    if not CA_RE.fullmatch(text):
        if action:
            await message.reply_text("That doesn't look like a Solana address.")
        return
    context.user_data["pending_ca"] = text
    context.user_data.pop("awaiting_ca", None)
    try:
        token = await lookup_token(text)
    except Exception:
        log.exception("Token lookup failed")
        await message.reply_text("Token lookup is temporarily unavailable. Please retry.")
        return
    if not token:
        await message.reply_text("I couldn't find an active Solana trading pair for that address.")
        return
    details = (
        f"<b>{escape(str(token['name']))} ({escape(str(token['symbol']))})</b>\n"
        f"Liquidity USD: {float(token.get('liquidity_usd') or 0):,.0f}\n"
        f"Market cap/FDV USD: {float(token.get('market_cap_usd') or 0):,.0f}\n"
        f"<a href=\"{escape(str(token['url']), quote=True)}\">View market pair</a>\n"
        f"<code>{text}</code>"
    )
    if action == "track":
        context.user_data["verified_track_token"] = text
        await message.reply_text(
            "🔎 <b>Token details found</b>\n\n" + details
            + "\n\nIs this the token you want to configure?",
            parse_mode="HTML", disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("➡️ Continue Buy Bot Setup", callback_data="track_continue")],
                [InlineKeyboardButton("✖️ Cancel", callback_data="menu")],
            ])
        )
    elif action == "promote":
        pool = context.application.bot_data["db"]
        if await pool.fetchval("SELECT 1 FROM token_bans WHERE mint=$1", text):
            await message.reply_text("This coin can't be promoted.")
            return
        min_liquidity = float(await configured_min_liquidity(pool))
        if float(token.get("liquidity_usd") or 0) < min_liquidity:
            await message.reply_text(
                f"This token needs at least ${min_liquidity:,.0f} in liquidity to qualify.\n\n" + details,
                parse_mode="HTML", disable_web_page_preview=True
            )
            return
        context.user_data["pending_promo_token"] = {
            "mint": text,
            "name": str(token.get("name") or "Unknown"),
            "symbol": str(token.get("symbol") or "TOKEN"),
            "liquidity_usd": float(token.get("liquidity_usd") or 0),
            "market_cap_usd": float(token.get("market_cap_usd") or 0),
        }
        await message.reply_text(
            "🔎 <b>Confirm this coin</b>\n\n" + details
            + "\n\nIs this your coin?",
            parse_mode="HTML", disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Yes, continue", callback_data="promote_confirm")],
                [InlineKeyboardButton("✏️ No, change coin", callback_data="promote_change")],
                [InlineKeyboardButton("⬅️ Back", callback_data="menu")],
            ])
        )
    else:
        await message.reply_text(
            "Token found. Would you like to track or promote it?\n\n" + details,
            parse_mode="HTML", disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🎯 Track it", callback_data="track"),
                InlineKeyboardButton("💎 Promote it", callback_data="promote"),
            ]])
        )

async def promotion_media_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not message or not context.user_data.get("awaiting_promo_media"):
        return
    file_id = None
    file_size = 0
    if message.photo:
        photo = message.photo[-1]
        file_id, file_size = photo.file_id, int(photo.file_size or 0)
    elif message.document:
        doc = message.document
        mime = (doc.mime_type or "").lower()
        filename = (doc.file_name or "").lower()
        if mime not in {"image/jpeg", "image/png", "image/webp", "image/gif"} and not filename.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif")):
            await message.reply_text("Please upload a JPEG, PNG, WebP, or GIF image.")
            return
        file_id, file_size = doc.file_id, int(doc.file_size or 0)
    if not file_id:
        await message.reply_text("Please upload an image or GIF.")
        return
    if file_size > 10 * 1024 * 1024:
        await message.reply_text("That file is larger than 10 MB. Please upload a smaller image.")
        return
    values = context.user_data.setdefault("promo_addon_values", {})
    values["media_file_id"] = file_id
    values["media"] = True
    context.user_data.pop("awaiting_promo_media", None)
    await message.reply_text(
        "✅ Image saved for your promotion.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("Continue to add-ons", callback_data="promo_addon_continue")]
        ]),
    )


async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    action = query.data
    if action == "promo_addon_pin":
        values = context.user_data.setdefault("promo_addon_values", {})
        values["pin"] = not bool(values.get("pin"))
        pending = context.user_data.get("pending_promo_checkout") or {}
        tier = pending.get("tier", "starter")
        duration = pending.get("duration", 3)
        await query.edit_message_text(
            "➕ <b>Promotion add-ons</b>\nSelect optional extras. Premium includes its standard top-slot pin.",
            parse_mode="HTML",
            reply_markup=promotion_addons_keyboard(tier, values),
        )
        return
    elif action == "promo_addon_back":
        pending = context.user_data.get("pending_promo_checkout") or {}
        await query.edit_message_text(
            "➕ <b>Promotion add-ons</b>\nSelect optional extras.",
            parse_mode="HTML",
            reply_markup=promotion_addons_keyboard(
                pending.get("tier", "starter"),
                context.user_data.setdefault("promo_addon_values", {}),
            ),
        )
        return
    elif action == "promo_addon_url":
        values = context.user_data.setdefault("promo_addon_values", {})
        values["url"] = True
        context.user_data["awaiting_promo_url"] = True
        await query.edit_message_text(
            "🌐 Send the full HTTPS website URL for the promotion button. Shortened links are not accepted.",
            reply_markup=back_keyboard(),
        )
        return
    elif action == "promo_addon_media":
        values = context.user_data.setdefault("promo_addon_values", {})
        values["media"] = True
        context.user_data["awaiting_promo_media"] = True
        await query.edit_message_text(
            "🖼️ Upload the image or GIF you want attached to the promotion. Images only; maximum 10 MB.",
            reply_markup=back_keyboard(),
        )
        return
    elif action in {"promo_addon_continue", "promo_addon_skip"}:
        pending = context.user_data.get("pending_promo_checkout") or {}
        values = context.user_data.setdefault("promo_addon_values", {})
        if action == "promo_addon_skip":
            values.clear()
            context.user_data.pop("awaiting_promo_url", None)
            context.user_data.pop("awaiting_promo_media", None)
        if values.get("url") and not values.get("custom_url"):
            await query.edit_message_text("Please add your HTTPS URL or choose Skip add-ons.")
            return
        if values.get("media") and not values.get("media_file_id"):
            await query.edit_message_text("Please upload your image/GIF or choose Skip add-ons.")
            return
        context.user_data["promo_addons_confirmed"] = (
            f"{pending.get('tier')}:{pending.get('duration')}:{pending.get('mint')}"
        )
        action = f"buy_duration:{pending.get('tier')}:{pending.get('duration')}"
    if action.startswith("queue_join:"):
        try:
            _, queue_tier, queue_duration = action.split(":")
            if queue_tier not in {"starter", "boost", "premium"} or int(queue_duration) not in {3, 6, 12, 24}:
                raise ValueError("invalid queue selection")
            context.user_data["queue_join_approved"] = (
                f"{queue_tier}:{int(queue_duration)}:{context.user_data.get('pending_ca')}"
            )
            action = f"buy_duration:{queue_tier}:{int(queue_duration)}"
        except (ValueError, TypeError):
            await query.edit_message_text("That queue request is no longer valid. Please choose your package again.")
            return
    if action.startswith("extend:"):
        if not update.effective_chat or update.effective_chat.type != "private":
            await query.edit_message_text("Open this extension request in a private chat with the bot.")
            return
        try:
            promotion_id = UUID(action.split(":", 1)[1])
        except (ValueError, TypeError):
            await query.edit_message_text("That extension request is invalid.")
            return
        pool = context.application.bot_data["db"]
        promotion = await pool.fetchrow(
            """SELECT p.id,p.mint,p.tier,p.ends_at,o.user_id,o.duration_hours
               FROM promotions p JOIN orders o ON o.id=p.order_id
               WHERE p.id=$1 AND p.status='live' AND p.ends_at>NOW()""",
            promotion_id,
        )
        if not promotion or int(promotion["user_id"]) != int(update.effective_user.id):
            await query.edit_message_text("This promotion is no longer eligible for extension.")
            return
        if os.getenv("ENABLE_PROMOTION_CHECKOUT", "false").strip().lower() not in {"1", "true", "yes"}:
            await query.edit_message_text("Promotion extensions are temporarily unavailable.")
            return
        if not os.getenv("SOLANA_RPC_URL", "").strip():
            await query.edit_message_text("Checkout is not configured. Please contact support.")
            return
        duration = int(promotion["duration_hours"])
        price = await configured_price(pool, str(promotion["tier"]), duration)
        if price is None:
            await query.edit_message_text("The current package price is unavailable. Please contact support.")
            return
        try:
            package_lamports = int(price * Decimal(1_000_000_000))
            if Decimal(package_lamports) / Decimal(1_000_000_000) != price:
                raise ValueError("Price precision exceeds lamports")
            order = await create_promotion_order(
                pool, update.effective_user.id, str(promotion["mint"]),
                str(promotion["tier"]), package_lamports,
                duration_hours=duration, lifetime_minutes=15,
                package_price_lamports=package_lamports,
                extension_of_promotion_id=promotion_id,
            )
        except (PaymentConfigurationError, ValueError) as exc:
            log.warning("Could not create promotion extension order: %s", exc)
            await query.edit_message_text("Extension checkout is temporarily unavailable. Please contact support.")
            return
        await query.edit_message_text(
            "💎 <b>Promotion extension order created</b>\n\n"
            f"Tier: <b>{escape(str(promotion['tier']).title())}</b> · {duration} hours\n"
            f"Amount due: <b>{order['amount_sol']:.9f} SOL</b>\n"
            f"Deposit address:\n<code>{order['wallet_address']}</code>\n\n"
            f"Payment deadline: <b>{order['expires_at'].strftime('%Y-%m-%d %H:%M UTC')}</b>\n"
            "Once payment is finalized, this live promotion's end time will be extended.",
            parse_mode="HTML", disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📋 My Promotions", callback_data="mypromos")],
                [InlineKeyboardButton("⬅️ Main menu", callback_data="menu")],
            ]),
        )
        return
    if action == "menu":
        await show_menu(update, context, edit=True)
    elif action == "track":
        context.user_data["awaiting_ca"] = "track"
        await query.edit_message_text(
            "🎯 <b>Track a Token</b>\nSend me the Solana contract address and I'll check it first.",
            parse_mode="HTML", reply_markup=back_keyboard()
        )
    elif action == "promote":
        context.user_data["awaiting_ca"] = "promote"
        await query.edit_message_text(
            "💎 <b>Buy Trending</b>\nSend me the contract address of the coin you want promoted.",
            parse_mode="HTML", reply_markup=back_keyboard()
        )
    elif action.startswith("settings:"):
        chat = update.effective_chat
        if not chat or chat.type == "private":
            await query.edit_message_text("Open /settings inside the group you want to configure.")
            return
        member = await context.bot.get_chat_member(chat.id, update.effective_user.id)
        if member.status not in ("administrator", "creator"):
            await query.answer("Only group admins can change these settings.", show_alert=True)
            return
        pool = context.application.bot_data["db"]
        parts = action.split(":")
        if len(parts) == 2 and parts[1] in {"min_menu", "whale_menu", "emoji_menu", "rate_menu"}:
            menus = {
                "min_menu": ("Choose minimum buy size", [("0.05 SOL","0.05"),("0.1 SOL","0.1"),("0.5 SOL","0.5"),("1 SOL","1"),("2 SOL","2")], "min_buy_sol"),
                "whale_menu": ("Choose whale threshold", [("2 SOL","2"),("5 SOL","5"),("10 SOL","10"),("25 SOL","25"),("50 SOL","50")], "whale_threshold_sol"),
                "emoji_menu": ("Choose buy alert emoji", [("🟢","🟢"),("🟩","🟩"),("💚","💚"),("🐸","🐸"),("🚀","🚀")], "buy_emoji"),
                "rate_menu": ("Choose alert cap per minute", [("5","5"),("10","10"),("20","20"),("30","30"),("60","60"),("120","120"),("Off","0")], "max_alerts_per_minute"),
            }
            title, options, field = menus[parts[1]]
            buttons = [[InlineKeyboardButton(label, callback_data=f"settings:set:{field}:{value}")] for label,value in options]
            buttons.append([InlineKeyboardButton("⬅️ Settings", callback_data="settings:home")])
            await query.edit_message_text(title, reply_markup=InlineKeyboardMarkup(buttons))
            return
        if len(parts) == 4 and parts[1] == "set":
            field, value = parts[2], parts[3]
            allowed = {
                "min_buy_sol": {"0.05","0.1","0.5","1","2"},
                "whale_threshold_sol": {"2","5","10","25","50"},
                "buy_emoji": {"🟢","🟩","💚","🐸","🚀"},
                "max_alerts_per_minute": {"0","5","10","20","30","60","120"},
            }
            if field not in allowed or value not in allowed[field]:
                await query.edit_message_text("Invalid setting value.")
                return
            typed_value = Decimal(value) if field in {"min_buy_sol", "whale_threshold_sol"} else int(value) if field == "max_alerts_per_minute" else value
            await pool.execute(f"UPDATE groups SET {field}=$2 WHERE chat_id=$1", chat.id, typed_value)
        elif len(parts) == 3 and parts[1] in {"promotion_tips","promote_button"} and parts[2] in {"0","1"}:
            field = parts[1]
            await pool.execute(f"UPDATE groups SET {field}=$2 WHERE chat_id=$1", chat.id, parts[2] == "1")
        elif action != "settings:home":
            await query.edit_message_text("Unknown setting. Use /settings to reopen the panel.")
            return
        row = await get_group(pool, chat.id)
        await query.edit_message_text(
            "⚙️ <b>Buy Bot Settings</b>\nChanges apply to this group only.",
            parse_mode="HTML", reply_markup=settings_keyboard(row),
        )
    elif action == "track_continue":
        mint = context.user_data.get("verified_track_token")
        if not mint or not CA_RE.fullmatch(str(mint)):
            await query.edit_message_text("Your token check expired. Tap Track a Token to start again.", reply_markup=back_keyboard())
            return
        pool = context.application.bot_data["db"]
        token = await lookup_token(mint)
        if not token:
            await query.edit_message_text("I can no longer verify an active market for this token. Please check the CA again.", reply_markup=back_keyboard())
            return
        # Include paused/newly-added groups too; live Telegram membership and admin
        # permissions below are the source of truth, not the tracking-active flag.
        rows = await pool.fetch(
            "SELECT chat_id,title,tracked_mint FROM groups ORDER BY title"
        )
        choices = []
        for row in rows:
            try:
                member = await context.bot.get_chat_member(int(row["chat_id"]), update.effective_user.id)
                bot_member = await context.bot.get_chat_member(int(row["chat_id"]), context.bot.id)
                if member.status in ("administrator", "creator") and bot_member.status == "administrator":
                    title = str(row["title"] or row["chat_id"])[:45]
                    choices.append([InlineKeyboardButton(title, callback_data=f"trackgroup:{row['chat_id']}")])
            except Exception:
                continue
        markup = InlineKeyboardMarkup(choices + [
            [InlineKeyboardButton("➕ Add Bot to a Group", url=f"https://t.me/{context.bot_data.get('bot_username','')}?startgroup=add")],
            [InlineKeyboardButton("⬅️ Back", callback_data="track")],
        ])
        if not choices:
            await query.edit_message_text(
                "✅ Token verified. I couldn't find a group where you're an admin and I'm already an admin. Add me to your group with admin permissions, then return here and continue.",
                reply_markup=markup,
            )
        else:
            await query.edit_message_text(
                "📍 <b>Choose a destination group</b>\nI'll only enable alerts in a group where you're an admin and I have admin permissions.",
                parse_mode="HTML", reply_markup=markup,
            )
    elif action.startswith("trackgroup:"):
        try:
            chat_id = int(action.split(":", 1)[1])
        except ValueError:
            await query.edit_message_text("Invalid group selection. Start again with Track a Token.")
            return
        mint = context.user_data.get("verified_track_token")
        if not mint or not CA_RE.fullmatch(str(mint)):
            await query.edit_message_text("Your token selection expired. Start again with Track a Token.", reply_markup=back_keyboard())
            return
        try:
            member = await context.bot.get_chat_member(chat_id, update.effective_user.id)
            bot_member = await context.bot.get_chat_member(chat_id, context.bot.id)
            group_chat = await context.bot.get_chat(chat_id)
        except Exception:
            await query.edit_message_text("I can't access that group right now. Check that I'm still a member and try again.")
            return
        if member.status not in ("administrator", "creator") or bot_member.status != "administrator":
            await query.edit_message_text("Setup stopped: you must be a group admin and I must have admin permissions.")
            return
        pool = context.application.bot_data["db"]
        if await pool.fetchval("SELECT 1 FROM token_bans WHERE mint=$1", mint):
            await query.edit_message_text("This token is blocked from tracking.")
            return
        token = await lookup_token(mint)
        if not token:
            await query.edit_message_text("Token market data is currently unavailable. Please retry.")
            return
        existing = await get_group(pool, chat_id)
        if existing and existing["tracked_mint"] and existing["tracked_mint"] != mint:
            context.chat_data["pending_track"] = {"mint": mint, "user_id": update.effective_user.id, "name": token["name"], "symbol": token["symbol"]}
            context.chat_data["pending_track_group_id"] = chat_id
            await query.edit_message_text(
                f"⚠️ <b>{escape(str(group_chat.title or chat_id))}</b> is already tracking another token. Replace it with <b>{escape(str(token['name']))} ({escape(str(token['symbol']))}</b>?",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Replace tracked token", callback_data="track_confirm"), InlineKeyboardButton("Cancel", callback_data="track_cancel")]]),
            )
            return
        await enable_group_tracking(context, chat_id, group_chat.title or str(chat_id), update.effective_user.id, mint)
        context.user_data.pop("verified_track_token", None)
        await query.edit_message_text(
            f"✅ <b>Buy bot setup complete</b>\n\nGroup: <b>{escape(str(group_chat.title or chat_id))}</b>\nToken: <b>{escape(str(token['name']))} ({escape(str(token['symbol']))})</b>\nCA: <code>{escape(mint)}</code>\n\nBuy alerts are now configured for this group. Group admins can use /settings to customize alerts.",
            parse_mode="HTML",
        )
    elif action == "promote_confirm":
        selected = context.user_data.get("pending_promo_token")
        if not selected or selected.get("mint") != context.user_data.get("pending_ca"):
            await query.edit_message_text("Your coin selection expired. Start /promote again.")
            return
        await query.edit_message_text(
            "💎 <b>Choose your promotion package</b>\n\n"
            f"<b>{escape(selected['name'])}</b> ({escape(selected['symbol'])})\n"
            f"CA: <code>{escape(selected['mint'])}</code>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("Starter", callback_data="buy_starter")],
                [InlineKeyboardButton("Boost", callback_data="buy_boost")],
                [InlineKeyboardButton("Premium", callback_data="buy_premium")],
                [InlineKeyboardButton("⬅️ Back", callback_data="promote")],
            ]),
        )
    elif action == "promote_change":
        context.user_data.pop("pending_promo_token", None)
        context.user_data["awaiting_ca"] = "promote"
        await query.edit_message_text(
            "💎 <b>Buy Trending</b>\nSend me the contract address of the coin you want promoted.",
            parse_mode="HTML", reply_markup=back_keyboard(),
        )
    elif action in {"buy_starter", "buy_boost", "buy_premium"}:
        tier = action.removeprefix("buy_")
        if tier not in {"starter", "boost", "premium"}:
            await query.edit_message_text("Invalid package. Start again.")
            return
        mint = context.user_data.get("pending_ca")
        if not mint or not CA_RE.fullmatch(str(mint)):
            await query.edit_message_text("Your token selection expired. Start /promote again.")
            return
        await query.edit_message_text(
            f"💎 <b>{tier.title()} package</b>\nChoose how long your paid promotion should run.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("3 hours", callback_data=f"buy_duration:{tier}:3")],
                [InlineKeyboardButton("6 hours", callback_data=f"buy_duration:{tier}:6")],
                [InlineKeyboardButton("12 hours", callback_data=f"buy_duration:{tier}:12")],
                [InlineKeyboardButton("24 hours", callback_data=f"buy_duration:{tier}:24")],
                [InlineKeyboardButton("⬅️ Back", callback_data="promote")],
            ]),
        )
    elif action.startswith("buy_duration:"):
        try:
            _, tier, duration_text = action.split(":")
            duration_hours = int(duration_text)
        except (ValueError, TypeError):
            await query.edit_message_text("Invalid package duration. Start again.")
            return
        if tier not in {"starter", "boost", "premium"} or duration_hours not in {3, 6, 12, 24}:
            await query.edit_message_text("Invalid package duration. Start again.")
            return
        mint_for_addons = context.user_data.get("pending_ca")
        addons_key = f"{tier}:{duration_hours}:{mint_for_addons}"
        if context.user_data.get("promo_addon_values_key") != addons_key:
            context.user_data["promo_addon_values"] = {}
            context.user_data["promo_addon_values_key"] = addons_key
            context.user_data.pop("promo_addons_confirmed", None)
        if context.user_data.get("promo_addons_confirmed") != addons_key:
            context.user_data["pending_promo_checkout"] = {
                "tier": tier, "duration": duration_hours, "mint": mint_for_addons,
            }
            context.user_data.setdefault("promo_addon_values", {})
            addon_pool = context.application.bot_data["db"]
            pin_amount = Decimal(str(await addon_pool.fetchval(
                "SELECT value FROM app_settings WHERE key='promo_addon_pin_1h'"
            ) or "0.3"))
            url_amount = Decimal(str(await addon_pool.fetchval(
                "SELECT value FROM app_settings WHERE key='promo_addon_custom_url'"
            ) or "0.1"))
            media_amount = Decimal(str(await addon_pool.fetchval(
                "SELECT value FROM app_settings WHERE key='promo_addon_media'"
            ) or "0.1"))
            pin_label = "Included with Premium" if tier == "premium" else f"{pin_amount} SOL"
            await query.edit_message_text(
                "➕ <b>Optional promotion add-ons</b>\n\n"
                f"One-hour pin: {pin_label}\n"
                f"Custom website button: {url_amount} SOL\n"
                f"Your image/GIF: {media_amount} SOL\n\n"
                "Choose any extras, then continue. The final amount is itemized before the deposit address.",
                parse_mode="HTML",
                reply_markup=promotion_addons_keyboard(tier, context.user_data["promo_addon_values"]),
            )
            return
        if os.getenv("ENABLE_PROMOTION_CHECKOUT", "false").strip().lower() not in {"1", "true", "yes"}:
            await query.edit_message_text(
                "Paid checkout is not open yet. Please check back later.",
                reply_markup=back_keyboard(),
            )
            return
        channel_id = os.getenv("TRENDING_CHANNEL_ID", "").strip()
        owner_id = os.getenv("OWNER_TELEGRAM_ID", "").strip()
        if not channel_id or not owner_id.isdigit() or not os.getenv("SOLANA_RPC_URL", "").strip():
            await query.edit_message_text(
                "Checkout is not configured yet. Please contact support."
            )
            return
        try:
            bot_user = await context.bot.get_me()
            channel_admin = await context.bot.get_chat_member(channel_id, bot_user.id)
            if channel_admin.status not in ("administrator", "creator") or (
                channel_admin.status == "administrator"
                and not getattr(channel_admin, "can_post_messages", False)
            ):
                await query.edit_message_text(
                    "The promotion channel is not ready to accept orders. Please contact support."
                )
                return
        except Exception:
            log.exception("Could not verify promotion channel permissions")
            await query.edit_message_text(
                "The promotion channel is temporarily unavailable. Please try again later."
            )
            return
        mint = context.user_data.get("pending_ca")
        if not mint or not CA_RE.fullmatch(str(mint)):
            await query.edit_message_text("Your token selection expired. Start /promote again.")
            return
        pool = context.application.bot_data["db"]
        if await pool.fetchval("SELECT 1 FROM token_bans WHERE mint=$1", mint):
            await query.edit_message_text("This token is not eligible for promotion.")
            return
        price = await configured_price(pool, tier, duration_hours)
        if price is None:
            await query.edit_message_text(
                f"The {tier.title()} tier is not configured yet. Please contact support."
            )
            return
        slots = await pool.fetchval(
            "SELECT value FROM app_settings WHERE key=$1", f"promo_slots_{tier}"
        )
        try:
            slot_limit = int(slots) if slots is not None else 0
        except (TypeError, ValueError):
            slot_limit = 0
        if slot_limit <= 0:
            await query.edit_message_text(
                f"The {tier.title()} promotion tier is currently unavailable. Please contact support."
            )
            return
        active_slots = int(await pool.fetchval(
            """SELECT COUNT(*) FROM promotions
               WHERE tier=$1 AND (
                 (status='live' AND ends_at>NOW()) OR status='publishing'
               )""",
            tier,
        ) or 0)
        queue_key = f"{tier}:{duration_hours}:{mint}"
        queue_approved = context.user_data.get("queue_join_approved") == queue_key
        if active_slots >= slot_limit and not queue_approved:
            next_slot = await pool.fetchval(
                """SELECT MIN(ends_at) FROM promotions
                   WHERE tier=$1 AND status='live' AND ends_at>NOW()""",
                tier,
            )
            queued_ahead = int(await pool.fetchval(
                "SELECT COUNT(*) FROM promotions WHERE tier=$1 AND status='queued'", tier
            ) or 0)
            estimate = (
                next_slot.strftime("%Y-%m-%d %H:%M UTC")
                if next_slot else "after the current publishing slot clears"
            )
            await query.edit_message_text(
                f"⏳ <b>{tier.title()} is full</b>\n"
                f"Current slots: {active_slots}/{slot_limit}\n"
                f"Queue ahead: {queued_ahead}\n"
                f"Estimated first slot release: <b>{estimate}</b>\n\n"
                "You won't be charged until you confirm and receive an order wallet. "
                "Queue order is FIFO within this tier.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("Join queue", callback_data=f"queue_join:{tier}:{duration_hours}")],
                    [InlineKeyboardButton("Choose another package", callback_data="promote_confirm")],
                    [InlineKeyboardButton("⬅️ Back", callback_data="menu")],
                ]),
            )
            return
        try:
            package_price_lamports = int(price * Decimal(1_000_000_000))
            if Decimal(package_price_lamports) / Decimal(1_000_000_000) != price:
                raise ValueError("Price must have no more than 9 decimal places")
            addon_values = context.user_data.get("promo_addon_values") or {}
            addon_lamports = 0
            if addon_values.get("pin") and tier != "premium":
                pin_price = Decimal(str(await pool.fetchval(
                    "SELECT value FROM app_settings WHERE key='promo_addon_pin_1h'"
                ) or "0.3"))
                addon_lamports += exact_sol_lamports(pin_price)
            if addon_values.get("url"):
                url_price = Decimal(str(await pool.fetchval(
                    "SELECT value FROM app_settings WHERE key='promo_addon_custom_url'"
                ) or "0.1"))
                addon_lamports += exact_sol_lamports(url_price)
            if addon_values.get("media"):
                media_price = Decimal(str(await pool.fetchval(
                    "SELECT value FROM app_settings WHERE key='promo_addon_media'"
                ) or "0.1"))
                addon_lamports += exact_sol_lamports(media_price)
            price_lamports = package_price_lamports + addon_lamports
            order = await create_promotion_order(
                pool, update.effective_user.id, mint, tier, price_lamports,
                duration_hours=duration_hours, add_on_lamports=addon_lamports,
                package_price_lamports=package_price_lamports,
                custom_url=addon_values.get("custom_url") if addon_values.get("url") else None,
                media_file_id=addon_values.get("media_file_id") if addon_values.get("media") else None,
                pin_addon=bool(addon_values.get("pin") and tier != "premium"),
            )
        except (PaymentConfigurationError, ValueError) as exc:
            log.warning("Could not create promotion order: %s", exc)
            await query.edit_message_text(
                "Checkout is temporarily unavailable. Please contact support."
            )
            return
        if queue_approved:
            await pool.execute(
                """UPDATE orders SET queue_joined_at=COALESCE(queue_joined_at,NOW()),
                   estimated_start_at=COALESCE(estimated_start_at,$2)
                   WHERE id=$1""",
                order["id"],
                await pool.fetchval(
                    """SELECT MIN(ends_at) FROM promotions
                       WHERE tier=$1 AND status='live' AND ends_at>NOW()""",
                    tier,
                ),
            )
            context.user_data.pop("queue_join_approved", None)
        await query.edit_message_text(
            "💎 <b>Promotion order created</b>\n\n"
            f"Tier: <b>{escape(tier.title())}</b> · {order['duration_hours']} hours\n"
            f"Package: {Decimal(package_price_lamports) / Decimal(1_000_000_000):.9f} SOL\n"
            f"Add-ons: {Decimal(addon_lamports) / Decimal(1_000_000_000):.9f} SOL\n"
            f"Total due: <b>{order['amount_sol']:.9f} SOL</b>\n"
            f"Deposit address:\n<code>{order['wallet_address']}</code>\n\n"
            f"Order expires: <b>{order['expires_at'].strftime('%Y-%m-%d %H:%M UTC')}</b>\n"
            f"Network: <b>{escape(os.getenv('SOLANA_CLUSTER', 'mainnet-beta'))}</b>\n"
            "Send SOL to this address on the configured Solana network. Use this address for this order only. "
            "The bot credits finalized on-time deposits automatically. Partial deposits are tracked; "
            "overpayments are held for manual review. Do not send tokens or NFTs.",
            parse_mode="HTML", disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📋 My Promotions", callback_data="mypromos")],
                [InlineKeyboardButton("⬅️ Main menu", callback_data="menu")],
            ]),
        )
    elif action == "trending":
        try:
            await collect_organic_trending(context.application.bot_data["db"])
            message = await render_trending(context)
        except Exception:
            log.exception("Could not load organic trending from menu")
            message = "🔥 <b>Organic Pump.fun Trending</b>\nMarket data is temporarily unavailable."
        await query.edit_message_text(
            message, parse_mode="HTML", reply_markup=back_keyboard(), disable_web_page_preview=True
        )
    elif action == "mypromos":
        message = await render_user_promotions(
            context.application.bot_data["db"], update.effective_user.id
        )
        await query.edit_message_text(
            message, parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("💎 Buy Trending", callback_data="promote")],
                [InlineKeyboardButton("⬅️ Back", callback_data="menu")],
            ]),
        )
    elif action == "track_confirm":
        pending = context.chat_data.get("pending_track")
        selected_group_id = context.chat_data.pop("pending_track_group_id", None)
        chat = update.effective_chat
        if selected_group_id is not None:
            chat = await context.bot.get_chat(selected_group_id)
        if not chat or not pending or pending.get("user_id") != update.effective_user.id:
            await query.edit_message_text("This replacement request has expired or belongs to another admin.")
            return
        member = await context.bot.get_chat_member(chat.id, update.effective_user.id)
        bot_member = await context.bot.get_chat_member(chat.id, context.bot.id)
        if member.status not in ("administrator", "creator") or bot_member.status != "administrator":
            await query.edit_message_text("Replacement stopped: you must still be a group admin and I must still have admin permissions.")
            return
        await enable_group_tracking(
            context, chat.id, chat.title or str(chat.id), update.effective_user.id, pending["mint"]
        )
        context.chat_data.pop("pending_track", None)
        await query.edit_message_text(
            f"✅ <b>Buy bot setup complete</b>\nGroup: <b>{escape(str(chat.title or chat.id))}</b>\n"
            f"Token: <b>{escape(str(pending['name']))} ({escape(str(pending['symbol']))})</b>\n"
            f"Mint: <code>{escape(str(pending['mint']))}</code>",
            parse_mode="HTML",
        )
    elif action == "track_cancel":
        pending = context.chat_data.get("pending_track")
        if pending and pending.get("user_id") == update.effective_user.id:
            context.chat_data.pop("pending_track", None)
        await query.edit_message_text("Token replacement cancelled.")
    elif action in {"admin_overview", "admin_orders", "admin_groups", "admin_review"}:
        if not is_owner(update.effective_user.id):
            await query.edit_message_text("Not authorized.")
            return
        pool = context.application.bot_data["db"]
        if action == "admin_overview":
            message = await admin_overview(pool)
        elif action == "admin_orders":
            message = await admin_orders(pool)
        elif action == "admin_groups":
            message = await admin_groups(pool)
        else:
            message = await admin_review(pool)
        await query.edit_message_text(
            message, parse_mode="HTML", reply_markup=admin_keyboard(),
            disable_web_page_preview=True,
        )
    elif action == "help":
        await query.edit_message_text(HELP_TEXT, parse_mode="HTML", reply_markup=back_keyboard())


async def on_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    change = update.my_chat_member
    if not change or change.chat.type == "private":
        return
    new_status = change.new_chat_member.status
    old_status = change.old_chat_member.status
    pool = context.application.bot_data["db"]
    if new_status in ("left", "kicked", "member"):
        # Preserve the selected mint, but pause alerts until the bot is an admin again.
        await pool.execute(
            "UPDATE groups SET is_active=FALSE WHERE chat_id=$1", change.chat.id
        )
        await sync_webhook_safely(pool, "bot removed or demoted")
        if new_status in ("left", "kicked"):
            return
        await context.bot.send_message(
            chat_id=change.chat.id,
            text="👋 Pumpfun Bot is here! Please promote me to admin before enabling buy alerts."
        )
        return
    if new_status == "administrator":
        # Register newly added groups so an admin can select them from the DM setup flow.
        await save_group(
            pool, change.chat.id, change.chat.title or str(change.chat.id),
            change.from_user.id,
        )
        await pool.execute(
            """UPDATE groups SET is_active=(tracked_mint IS NOT NULL),title=$2
               WHERE chat_id=$1""", change.chat.id, change.chat.title or str(change.chat.id)
        )
        await sync_webhook_safely(pool, "bot promoted to administrator")
        if old_status != "administrator":
            await context.bot.send_message(
                chat_id=change.chat.id,
                text=(
                    "🤖 <b>Pumpfun Buy Bot is ready in this group</b>\n\n"
                    "This group is your buy-alert feed. Once an admin selects a token, "
                    "qualifying buys will appear here with the SOL spent, tokens received, "
                    "buyer wallet and transaction links.\n\n"
                    "<b>Group admin commands</b>\n"
                    "/track &lt;CA&gt; — verify and track a token\n"
                    "/status — see the current tracked token\n"
                    "/minbuy — view or change the minimum buy\n"
                    "/maxalerts — set the alert rate limit\n"
                    "/stoptrack — pause tracking\n\n"
                    "Use the private DM with the bot for the guided token setup."
                ),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🎯 Track a Token", url=f"https://t.me/{context.application.bot_data.get('bot_username','')}?start=track")
                ]]),
            )


async def on_group_migrate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not message or not message.migrate_to_chat_id:
        return
    old_id = message.chat_id
    new_id = message.migrate_to_chat_id
    pool = context.application.bot_data["db"]
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """INSERT INTO groups(chat_id,title,owner_user_id,tracked_mint,tracked_since,
                       is_active,min_buy_sol,buy_emoji,whale_threshold_sol,media_url,website_url,
                       x_url,telegram_url,promotion_tips,promote_button,last_tip_at,created_at,
                       max_alerts_per_minute)
                   SELECT $2,title,owner_user_id,tracked_mint,tracked_since,is_active,min_buy_sol,
                       buy_emoji,whale_threshold_sol,media_url,website_url,x_url,telegram_url,
                       promotion_tips,promote_button,last_tip_at,created_at,max_alerts_per_minute
                   FROM groups WHERE chat_id=$1
                   ON CONFLICT(chat_id) DO UPDATE SET
                       title=EXCLUDED.title,owner_user_id=EXCLUDED.owner_user_id,
                       tracked_mint=EXCLUDED.tracked_mint,tracked_since=EXCLUDED.tracked_since,
                       is_active=EXCLUDED.is_active,min_buy_sol=EXCLUDED.min_buy_sol,
                       max_alerts_per_minute=EXCLUDED.max_alerts_per_minute""",
                old_id, new_id
            )
            await conn.execute(
                """INSERT INTO buy_alert_deliveries
                       (signature,chat_id,status,attempts,last_error,sent_at,created_at,updated_at)
                   SELECT signature,$2,status,attempts,last_error,sent_at,created_at,updated_at
                   FROM buy_alert_deliveries WHERE chat_id=$1
                   ON CONFLICT(signature,chat_id) DO UPDATE SET
                       status=CASE WHEN buy_alert_deliveries.status='sent'
                                         OR EXCLUDED.status='sent'
                                   THEN 'sent' ELSE EXCLUDED.status END,
                       attempts=GREATEST(buy_alert_deliveries.attempts,EXCLUDED.attempts),
                       last_error=COALESCE(EXCLUDED.last_error,buy_alert_deliveries.last_error),
                       sent_at=COALESCE(buy_alert_deliveries.sent_at,EXCLUDED.sent_at),
                       updated_at=GREATEST(buy_alert_deliveries.updated_at,EXCLUDED.updated_at)""",
                old_id, new_id
            )
            await conn.execute(
                """INSERT INTO alert_rate_events(signature,chat_id,created_at)
                   SELECT signature,$2,created_at FROM alert_rate_events WHERE chat_id=$1
                   ON CONFLICT(signature,chat_id) DO NOTHING""",
                old_id, new_id
            )
            await conn.execute("DELETE FROM buy_alert_deliveries WHERE chat_id=$1", old_id)
            await conn.execute("DELETE FROM alert_rate_events WHERE chat_id=$1", old_id)
            await conn.execute("DELETE FROM groups WHERE chat_id=$1", old_id)


POLLING_LEADER_LOCK_ID = 72419033


async def acquire_polling_leadership(pool):
    """Hold a PostgreSQL session lock so overlapping Railway replicas cannot poll Telegram."""
    connection = await pool.acquire()
    try:
        acquired = await connection.fetchval(
            "SELECT pg_try_advisory_lock($1)", POLLING_LEADER_LOCK_ID
        )
    except Exception:
        await pool.release(connection)
        raise
    if not acquired:
        await pool.release(connection)
        raise RuntimeError(
            "Another bot instance already owns Telegram polling; refusing to start a second poller"
        )
    return connection


async def post_init(application: Application) -> None:
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL is required")
    pool = await create_pool(database_url)
    await migrate(pool)
    # Railway rolling deploys can briefly overlap old and new replicas. Telegram
    # permits only one getUpdates poller, so hold a DB session lock for this process.
    application.bot_data["polling_leader_conn"] = await acquire_polling_leadership(pool)
    application.bot_data["db"] = pool
    application.bot_data["payment_http"] = httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0))
    if application.job_queue:
        application.job_queue.run_repeating(
            refresh_trending_job, interval=60, first=10, name="organic-trending-refresh"
        )
        # Prefer a single shared enhanced webhook over serial per-mint polling.
        # Keep legacy polling only as an explicit fallback when no webhook URL is configured.
        if os.getenv("HELIUS_WEBHOOK_URL", "").strip():
            application.job_queue.run_repeating(
                sync_helius_webhook_job, interval=60, first=5,
                name="helius-webhook-subscription-sync"
            )
        elif os.getenv("HELIUS_API_KEY", "").strip():
            application.job_queue.run_repeating(
                poll_helius_job,
                interval=max(10, int(os.getenv("HELIUS_POLL_INTERVAL_SECONDS", "20"))),
                first=5, name="helius-buy-alert-poll"
            )
        application.job_queue.run_repeating(
            payment_watch_job, interval=15, first=15, name="promotion-payment-watch"
        )
        application.job_queue.run_repeating(
            promotion_lifecycle_job, interval=30, first=30,
            name="paid-promotion-lifecycle"
        )
    me = await application.bot.get_me()
    application.bot_data["bot_username"] = me.username or ""
    if os.getenv("HELIUS_API_KEY", "").strip() and os.getenv("HELIUS_WEBHOOK_URL", "").strip():
        webhook_id = await sync_webhook_safely(pool, "startup")
        if webhook_id:
            log.info("Helius shared enhanced-webhook mode active")
        else:
            log.error("Helius API key and endpoint are set, but webhook subscription is NOT active")
    elif os.getenv("HELIUS_API_KEY", "").strip():
        log.warning("HELIUS_WEBHOOK_URL is not configured; using legacy per-mint polling")
    else:
        log.warning("HELIUS_API_KEY is not configured; automatic buy alerts are disabled")
    log.info("Started as @%s; PostgreSQL ready", me.username)


async def post_shutdown(application: Application) -> None:
    pool = application.bot_data.get("db")
    payment_http = application.bot_data.get("payment_http")
    if payment_http:
        await payment_http.aclose()
    leader_conn = application.bot_data.get("polling_leader_conn")
    if pool and leader_conn:
        try:
            await leader_conn.execute(
                "SELECT pg_advisory_unlock($1)", POLLING_LEADER_LOCK_ID
            )
        finally:
            await pool.release(leader_conn)
    if pool:
        await pool.close()


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log Telegram update failures with a consistent application-level message."""
    log.error("Unhandled Telegram update error", exc_info=context.error)


def main() -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is required")
    app = Application.builder().token(token).post_init(post_init).post_shutdown(post_shutdown).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("track", track_command))
    app.add_handler(CommandHandler("stoptrack", stoptrack_command))
    app.add_handler(CommandHandler("untrack", stoptrack_command))
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CommandHandler("minbuy", minbuy_command))
    app.add_handler(CommandHandler("maxalerts", maxalerts_command))
    app.add_handler(CommandHandler("settings", settings_command))
    app.add_handler(CommandHandler("trending", trending_command))
    app.add_handler(CommandHandler("promote", promote_command))
    app.add_handler(CommandHandler("mypromos", mypromos_command))
    app.add_handler(CommandHandler("support", support_command))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("order", order_command))
    app.add_handler(CommandHandler("price", price_command))
    app.add_handler(CommandHandler("addonprice", addonprice_command))
    app.add_handler(CommandHandler("minliquidity", minliquidity_command))
    app.add_handler(CommandHandler("slots", slots_command))
    app.add_handler(CommandHandler("ban", ban_command))
    app.add_handler(CommandHandler("unban", unban_command))
    app.add_handler(CommandHandler("promoremove", promoremove_command))
    app.add_handler(CommandHandler("refundrecord", refundrecord_command))
    app.add_handler(CallbackQueryHandler(callbacks))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, promotion_media_message))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message))
    app.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.StatusUpdate.MIGRATE, on_group_migrate))
    app.add_error_handler(error_handler)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
