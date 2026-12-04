# Pumpfun Bot

Async Python Telegram bot for Solana buy tracking, organic Pump.fun trending, and clearly separated paid promotions. Product behavior is based on the supplied 11-page blueprint.

## Current milestone

The `main` branch currently contains the merged WIP full-stack implementation from `build/full-stack`. The project has a Telegram bot, PostgreSQL migrations, a Helius group buy-alert webhook, organic trending, and a gated paid promotion order/payment/publishing pipeline. Refunds, treasury settlement, key recovery, live integration testing, and production validation remain incomplete. Do not treat the merge as a production release.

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

1. Finish group tracker hardening and validate against real Pump.fun transaction fixtures. Group-level alert caps, bot-admin-loss pause/resume, and Telegram group migration handling are now implemented.
2. Improve organic trending: candidate coverage, sell-side wallet matching, coordinated-wallet heuristics, holder growth, and optional organic-channel publishing. Current distinct-wallet counts only cover transactions observed after a mint enters the bounded Helius subscription set.
3. Complete paid promotions: add-ons, treasury sweep, refunds, and owner reconciliation. Initial tier checkout, unique encrypted deposit wallets, finalized SOL payment detection, partial/over/late payment classification, and customer notifications are implemented but gated off by default.
4. Expand owner operations with payment reconciliation/refund/sweep controls and end-to-end tests. Basic admin views, price/slot configuration storage, token bans, promotion removal, and audit logging are implemented.

## When to use Railway

**Wait until the application has a runnable entrypoint, migrations, and passing tests.** Then create a Railway project with two services (Telegram worker and public webhook API) plus Railway PostgreSQL. Set variables from `.env.example` in Railway Variables, attach the database, deploy to staging, and test with a private group and Solana devnet before mainnet payments. The current bot uses Telegram polling; run `webhook.py` as a separate ASGI service for Helius delivery. Do not configure a live Helius webhook or accept customer payments until staging validation is complete.

## Safety

Per-order wallet secrets are encrypted at rest, but automated settlement, refunds, and sweeping must not be enabled until reviewed and tested on devnet with idempotent reconciliation. Organic and paid feeds remain separate by design.


## Implementation progress

### Implemented on `build/full-stack`
- Async Telegram bot and DM menu navigation, including persistent My Promotions history.
- PostgreSQL connection pool and idempotent SQL migration runner.
- DexScreener token-pair lookup for Solana mint validation and metadata.
- Group `/track <mint>`, `/status`, `/stoptrack`, and `/minbuy <SOL>` commands with Telegram admin checks.
- Explicit admin confirmation before replacing a group's existing tracked mint.
- Token-ban check before enabling a tracked mint.
- Owner-only admin panel for overview, recent orders and tracked groups; audited `/price`, `/slots`, `/ban`, `/unban`, and `/promoremove` operations.
- Serialized PostgreSQL migrations so the bot and webhook services can safely start against the same database.
- GitHub Actions compile and unit-test checks.

### Implemented in progress
- Helius enhanced-webhook receiver with authenticated delivery, buy parsing, per-group minimum threshold, transaction deduplication, and retryable delivery records. Failed Telegram deliveries return HTTP 503 for redelivery; already-sent group alerts remain idempotent.
- Organic candidate mints are included in a bounded Helius subscription; observed buy events are stored by signature/mint and used to display five-minute distinct buyer-wallet counts and top-wallet concentration. This is partial observation, not complete chain-wide coverage or proof of wash trading.
- Automatic Helius webhook creation/update to mirror active tracked mints, once Helius API key, public webhook URL and shared secret are configured.
- Configurable per-group alert caps (`/maxalerts`, 0–120/minute), admin-loss pause/resume, and Telegram supergroup migration handling. `/mypromos` now reads the user’s persisted order/promotion history.
- Organic trending collector and DM leaderboard are implemented in an initial form; broader candidate coverage, coordinated-wallet detection, holder growth, and channel publishing remain.
- Paid promotion checkout foundation: Starter (6h), Boost (12h), Premium (24h), unique per-order Solana deposit wallets, Fernet-encrypted key material, finalized RPC payment reconciliation, idempotent signature recording, 30-minute order windows, partial/over/late payment handling, queued paid promotions, sponsored channel publishing with per-tier slot caps, automatic expiry edits, owner removal of live sponsored posts, and customer status notifications. Checkout is disabled by default; refunds and sweeping are not implemented.
- Integration tests and end-to-end deployment verification. CI unit tests cover buy parsing, rate-limit admission/retry idempotency, finalized SOL deposit parsing, encrypted keypair serialization, exact-mint DexScreener lookup, HTML escaping, and organic score/normalization. No live Telegram, PostgreSQL, Helius, or Solana integration test has been performed.

Do not deploy this branch to production yet. GitHub Actions compile and unit tests are passing, but no live Telegram/PostgreSQL/Helius/Solana integration test has been performed.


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


## Group alert controls

- `/minbuy` shows the current SOL threshold; `/minbuy 0.25` changes it.
- `/maxalerts` shows the per-minute group cap; `/maxalerts 20` sets it. Set `/maxalerts 0` to suppress alerts. The cap is enforced with a PostgreSQL advisory lock and a rolling one-minute event table, and Helius retries for an already-admitted signature remain eligible.
- If the bot is demoted or removed, tracking is paused while the selected mint is preserved. Restoring admin status resumes tracking. Telegram group-to-supergroup migration carries the group configuration and alert delivery state to the new chat ID.
- Buy spend estimation intentionally does not fall back to arbitrary native SOL transfers; this avoids treating rent, tips, or unrelated transfers as a swap purchase. Enhanced balance deltas still require validation against real Pump.fun fixtures.



## Owner operations (implemented, checkout still disabled)

Set `OWNER_TELEGRAM_ID` to the numeric Telegram user ID authorized to administer the bot. Owner-only commands:
- `/admin` — overview, recent orders, active tracked groups.
- `/price starter 1.5` — store a tier price in PostgreSQL (amount is SOL).
- `/slots starter 5` — store a tier slot cap.
- `/ban <mint> [reason]` and `/unban <mint>` — manage token bans; banning pauses matching group tracking.
- `/promoremove <promotion-uuid>` — mark a promotion removed.

These settings and admin views are not a complete payment operations system. The checkout code can generate encrypted per-order wallets and reconcile finalized deposits when explicitly enabled, but it is disabled by default. Refunds, automated treasury sweeps, key recovery, and independent custody review are not implemented. Do not advertise or accept paid promotions yet.


## Paid promotion checkout foundation (not launch-ready)

The bot can create a one-time deposit address per promotion order and encrypt the generated keypair bytes with `WALLET_ENCRYPTION_KEY`. It polls `SOLANA_RPC_URL` for finalized transactions, measures the deposit address balance delta, and records signatures idempotently. Orders support a 30-minute payment window, cumulative partial payments, expired/late payment review, overpayment review, and user notifications. Paid exact-amount orders create a queued promotion. When enabled and a channel is configured, paid placements publish with a distinct `SPONSORED · PROMOTED` label, are queued against per-tier slot caps, and are edited when their duration expires; failed expiry edits are retried idempotently until Telegram confirms the edit. Overpaid orders create a promotion in `payment_review` and are not queued.

To configure tier pricing, the owner uses `/price starter 1.5`, `/price boost 3`, and `/price premium 5` (example values only). The bot requires a valid Fernet key and a Solana mainnet RPC endpoint for wallet creation and monitoring. `ENABLE_PROMOTION_CHECKOUT` defaults to `false`; keep it false until staging verification and custody/refund controls are complete. Set it to true only in an isolated staging environment with test funds after reviewing the wallet-custody implications.

**Custody boundary:** deposit private keys are encrypted in PostgreSQL, but automated sweeping, refunds, key rotation, recovery, and treasury settlement are not implemented. A Telegram publish timeout is placed in `publish_uncertain` for manual review instead of being blindly retried, to avoid duplicate paid channel posts. Funds sent to generated order addresses can remain stranded. Do not enable mainnet checkout or solicit customer payments until those controls and an independent security review are complete. A finalized RPC response is used as confirmation; no live-chain reconciliation test has been performed yet.



### Paid-promotion operational configuration
- Set `TRENDING_CHANNEL_ID` to the target channel. The bot must be an administrator with permission to post and edit messages.
- Configure `SOLANA_RPC_URL`, `WALLET_ENCRYPTION_KEY`, and `OWNER_TELEGRAM_ID` before creating orders.
- Set tier prices with `/price starter <SOL>`, `/price boost <SOL>`, and `/price premium <SOL>`; set each tier's concurrent live slot cap with `/slots <tier> <count>`.
- Set `ENABLE_PROMOTION_CHECKOUT=true` only after controlled staging checks. It defaults to false and blocks new orders and queued publishing.
- Duplicate clicks reuse an existing open order for the same user/token/tier. A user may have at most three open orders at once.
- Paid posts use a separate sponsored label and are never added to the organic leaderboard. Publishing time begins only when a channel post succeeds. Telegram send timeouts are moved to manual review rather than retried blindly. Expired-post edits are persisted as pending and retried until Telegram accepts the edit.



### Verified manual refunds

The owner can inspect a specific order with `/order <order-uuid>`; this displays its deposit address, recorded payment signatures, cumulative receipts, and any verified refunds. The owner panel's manual-review queue includes overpayments, late deposits, rejected promotions, uncertain Telegram publishes, and partially paid expired orders.

Refunds are still sent manually from the configured `MAIN_WALLET_ADDRESS` using an independently controlled wallet workflow. After a refund is finalized, record it with. The verifier now requires an explicit parsed System Program transfer from the configured treasury to the stated recipient, in addition to consistent balance deltas:

```text
/refundrecord <order-uuid> <recipient-wallet> <amount-SOL> <transaction-signature>
```

The bot independently fetches the finalized transaction and requires the exact SOL credit to the stated recipient plus a sufficient debit from `MAIN_WALLET_ADDRESS`. It prevents duplicate signatures and caps cumulative recorded refunds at the order's finalized receipts. It does **not** sign or send refunds, sweep deposit wallets, or recover customer private keys. Keep checkout disabled until manual refund and treasury operations have been exercised on devnet and custody controls reviewed.


### Payment operations hardening
- Refund recording rejects transactions that merely happen to show a recipient credit and treasury debit; it requires the parsed System Program transfer instruction to identify the configured treasury as the source, the stated recipient as destination, and the exact requested lamport amount.
- Deposit signature scans request the latest 1,000 finalized signatures for each unique order wallet rather than only 25, reducing the chance that incidental wallet activity hides a payment before reconciliation.
- Customer payment-status notifications use short database-backed claims so concurrent bot workers do not send the same status update simultaneously. A failed Telegram send becomes retryable when its two-minute claim expires.
