# Pumpfun Bot

Async Telegram bot for Solana token buy tracking, organic Pump.fun trending, and clearly labelled paid promotions.

## Current milestone: Stage 1

This commit provides the Python `python-telegram-bot` async application skeleton and the DM menu/navigation. Tracking, market-data ingestion, PostgreSQL persistence, payments, promotions, and admin controls are intentionally not active yet; they will be added in the requested order.

## Run locally

Requirements: Python 3.11+ and a Telegram bot token from @BotFather.

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\\Scripts\\activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env and set TELEGRAM_BOT_TOKEN
set -a; source .env; set +a
python bot.py
```

The bot token is read only from `TELEGRAM_BOT_TOKEN`. Never commit `.env`, wallet keys, API keys, or private keys.

## Stage 1 behavior

- `/start` displays the welcome menu.
- Add to Group opens Telegram's group picker using a `startgroup` deep link.
- Track a Token and Buy Trending collect and base58-validate a Solana address.
- A standalone valid address asks whether to track or promote it.
- Trending, My Promotions, Help, and Back navigation are wired with inline keyboards.
- `/track`, `/trending`, `/promote`, `/mypromos`, and `/support` commands are registered.

## Roadmap

1. Bot skeleton and DM menu (this commit).
2. `/track` plus live buy detection (Helius stream/webhook and swap-direction parsing).
3. Group settings and moderation-safe alert delivery.
4. Organic trending, independent of payments.
5. Paid orders, unique order wallets, on-chain payment monitoring and refunds.
6. Promoted templates, queueing, reminders and expiry.
7. Owner-only admin panel.

PostgreSQL migrations, Helius integration, and wallet custody are not enabled in this milestone. Before enabling payments in production, use audited key encryption/custody and verify payment/refund flows on devnet.
