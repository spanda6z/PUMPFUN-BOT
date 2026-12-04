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
2. Organic trending: Pump.fun candidate discovery, DexScreener market-data enrichment, liquidity/age/activity scoring, and a separate DM leaderboard. Paid boosts, profiles, ads, and promotion orders are excluded from the score.
3. Paid promotions: coin screening, tier/duration/add-on checkout, slot queues, unique order wallets, confirmed payment reconciliation, under/over/late payment handling, refunds, sweep, reminders and expiry.
4. Owner admin panel, audit trail, analytics and automated tests.

## When to use Railway

**Wait until the application has a runnable entrypoint, migrations, and passing tests.** Then create a Railway project with two services (Telegram worker and public webhook API) plus Railway PostgreSQL. Set variables from `.env.example` in Railway Variables, attach the database, deploy to staging, and test with a private group and Solana devnet before mainnet payments. The current bot uses Telegram polling; a Helius webhook must run as a separate ASGI service once implemented. Do not configure a live Helius webhook or accept customer payments against Stage 1.

## Safety

The schema anticipates encrypted per-order wallet secrets and payment/promotion audit rows. Actual wallet custody, automated settlement, refunds, and sweeping must not be enabled until reviewed and tested on devnet with idempotent reconciliation. Organic and paid feeds remain separate by design.


## Implementation progress

### Implemented on `build/full-stack`
- Async Telegram bot skeleton and DM menu navigation.
- PostgreSQL connection pool and idempotent SQL migration runner.
- DexScreener token-pair lookup for Solana mint validation and metadata.
- Group `/track <mint>`, `/status`, `/stoptrack`, and `/minbuy <SOL>` commands with Telegram admin checks.
- Explicit admin confirmation before replacing a group's existing tracked mint.
- Token-ban check before enabling a tracked mint.
- GitHub Actions compile/dependency smoke check.

### Implemented in progress
- Helius enhanced-webhook receiver with authenticated delivery, buy parsing, per-group minimum threshold, transaction deduplication, and retryable delivery records. Failed Telegram deliveries now return HTTP 503 so Helius can redeliver the event; already-sent group alerts remain idempotent.
- Automatic Helius webhook creation/update to mirror active tracked mints, once Helius API key, public webhook URL and shared secret are configured.
- Additional group settings, rate limits, buyer/holder analytics, and admin-loss handling.
- Organic trending collector and DM leaderboard are implemented in an initial form; broader candidate coverage, wash-trade detection, holder growth, and channel publishing remain.
- Paid promotion orders, payment verification, encrypted per-order wallets, scheduling, refunds, and owner panel.
- Integration tests and end-to-end deployment verification. Unit tests cover the buy parser and organic score/normalization, but have not yet been run in CI.

Do not deploy this branch to production yet. CI is added, but no successful workflow run or live Telegram/PostgreSQL test has been verified in this session.


## Organic trending (initial implementation)

The collector polls Pump.fun's public frontend routes for candidate mints, enriches them in batches through DexScreener's Solana token endpoint, and stores the current leaderboard in `trending_snapshots`. Each refresh is also recorded in `trending_history` (14-day retention) so later scoring work can compare observed market movement over time. Concurrent refresh writes are serialized with a PostgreSQL advisory transaction lock. The Telegram Trending menu and `/trending` command show the organic leaderboard with DexScreener chart links. Ranking uses observed market volume, transaction counts, buy/sell balance, and liquidity; paid boost/profile/order data is not fetched or scored. Candidate frontend routes are undocumented and can change without notice. Observed buyer-wallet events are now collected from Helius enhanced webhooks for fresh candidate mints, with a five-minute distinct-wallet count and top-wallet concentration heuristic shown in the leaderboard. This is only the subset of buys observed after a candidate has been subscribed; it is not complete chain-wide unique-buyer coverage and is not a definitive wash-trade detector. Sell-side wallet matching, coordinated-wallet detection, holder growth, and public-channel publishing remain unimplemented. Helius subscriptions are synchronized every five minutes and the candidate subscription count is bounded by `TRENDING_WEBHOOK_MINT_LIMIT`.

## Helius buy-alert receiver (Stage 3)

The Helius receiver is a separate ASGI service in `webhook.py`. Deploy the same repository as a second Railway service and override its start command to:

```sh
uvicorn webhook:app --host 0.0.0.0 --port $PORT
```

Configure these variables on **both** the Telegram worker and webhook service:
- `DATABASE_URL` — same PostgreSQL database.
- `TELEGRAM_BOT_TOKEN` — used by the webhook service to deliver group alerts.
- `HELIUS_WEBHOOK_SECRET` — a long random secret.
- `HELIUS_API_KEY` and `HELIUS_WEBHOOK_URL` — enable the bot to create/update one shared Helius webhook automatically. The webhook ID is stored in PostgreSQL. Configure Helius to send it as the `Authorization: Bearer <secret>` header (or `X-Helius-Secret`).

Set `HELIUS_WEBHOOK_URL` to `https://<your-webhook-service-domain>/webhook/helius`. The bot creates an **enhanced** webhook with `SWAP`, `BUY`, and `SELL` transaction types and automatically mirrors active tracked mints on startup, `/track`, and `/stoptrack`. This implementation authenticates the request, checks successful swap events for received tokens, estimates SOL spent from enhanced account balance changes/native transfers, applies each group's minimum-buy threshold, deduplicates signatures, and records per-chat delivery state for retry on Helius redelivery.

Health check: `GET /health`.

**Important limitations before production:** the Helius integration has not been exercised against live Pump.fun transactions or a deployed endpoint. Subscription creation/update is automated after configuration, but must be verified in a staging Helius account. Buy parsing currently depends on the enhanced payload's `SWAP` type and account balance deltas, so validate it against real Pump.fun buys and sells on devnet/test data before mainnet use. No production Helius webhook has been registered, and no Railway service has been deployed.
