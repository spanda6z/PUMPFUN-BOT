# Pumpfun Bot

Async Python Telegram bot for Solana buy tracking, organic Pump.fun trending, and clearly separated paid promotions. Product behavior is based on the supplied 11-page blueprint.

## Current milestone

The `main` branch contains Stage 1: Telegram DM menu and navigation. This branch (`build/full-stack`) adds deployment scaffolding, environment templates, dependencies for PostgreSQL/Solana/Helius/webhooks, and an initial relational schema. These foundations are not a claim that all production features are complete.

## Local setup

Python 3.12+ and PostgreSQL are required.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Fill in your own Telegram token and database connection.
python bot.py
```

Never commit `.env`, API keys, bot tokens, private keys, or wallet encryption keys. Generate a Fernet key with:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

## Remaining implementation and verification

1. Group tracker: admin authorization, one tracked mint per group, replacement confirmation, Helius swap parser, duplicate protection, minimum-buy/rate limits, settings and group migration handling.
2. Organic trending: normalized DEX/Pump.fun signals, wash-trade/liquidity/age filters, persistent leaderboard edit. Paid orders must never affect organic score.
3. Paid promotions: coin screening, tier/duration/add-on checkout, slot queues, unique order wallets, confirmed payment reconciliation, under/over/late payment handling, refunds, sweep, reminders and expiry.
4. Owner admin panel, audit trail, analytics and automated tests.

## When to use Railway

**Wait until the application has a runnable entrypoint, migrations, and passing tests.** Then create a Railway project with two services (Telegram worker and public webhook API) plus Railway PostgreSQL. Set variables from `.env.example` in Railway Variables, attach the database, deploy to staging, and test with a private group and Solana devnet before mainnet payments. The current bot uses Telegram polling; a Helius webhook must run as a separate ASGI service once implemented. Do not configure a live Helius webhook or accept customer payments against Stage 1.

## Safety

The schema anticipates encrypted per-order wallet secrets and payment/promotion audit rows. Actual wallet custody, automated settlement, refunds, and sweeping must not be enabled until reviewed and tested on devnet with idempotent reconciliation. Organic and paid feeds remain separate by design.
