# Automation & Systems Engineering Demos

Working, test-verified prototypes built to solve real operational bottlenecks—**zero manual re-keying, zero silent data loss, and automated QA built in**.

Every folder below contains runnable code and automated tests you can execute locally in under a minute.

---

## Live Demos

### 7. [Docker + Self-Hosted n8n + Website Audit Microservice (Phase 1 PoC)](./vps-audit-microservice/)
**Business outcome:** Deploy an isolated website speed, WCAG, and vendor audit microservice + sub-60-second inbound speed-to-lead router on an existing VPS with zero downtime on live apps.
- `docker-compose.yml` on isolated `cq_net` with strict `127.0.0.1` bindings, 5.0 GB total `mem_limit` cap, `shm_size: "1gb"`, and `--disable-dev-shm-usage`, plus non-disruptive `nginx-vhosts.conf` and PostgreSQL 16 `schema.sql`.
- `audit_service.py` implements mandatory SSRF CIDR/DNS hardening (HTTP 400), 3 scans/IP/hour rate limiting (HTTP 429), high-priority preemption with `< 1.5 GB` RAM batch pause, daily API spend circuit breakers, legacy legal vendor/overlay/pre-consent tracker detection, HTML scorecard rendering, and HMAC + strict `sms_consent === true` Twilio routing.
- **Verified:** 8/8 automated tests passing (`python3 test_audit_service.py`), Python standard library only.

### 1. [MS Access to SQL Server Migration & Validation](./access-to-sqlserver-migration/)
**Business outcome:** Migrate legacy MS Access tables and management reports to SQL Server without silent row drops, broken dates, or duplicate records.
- Generates production T-SQL (`CREATE TABLE`, foreign keys, indexes, and recreated management `CREATE VIEW` reports).
- Cleanses messy dates/currency strings and quarantines null IDs, duplicates, and orphan foreign keys with exact row numbers.
- Verifies **row-count reconciliation + SHA-256 column checksums** and produces an HTML audit report.
- **Verified:** 7/7 automated tests passing (`python3 test_migration.py`), Python standard library only.

### 2. [On-Brand Batch Asset Generator & Compliance Auditor](./on-brand-batch-generator/)
**Business outcome:** Produce consistent social, ebook, and campaign packs at scale without off-brand AI drift.
- Locks exact hex palette, typography scale, safe margins, and logo lockup in `brand_kit.json`.
- Batch-renders LinkedIn (1200×627), Instagram (1080×1080), and Ebook Cover (1000×1400) PNGs plus a multi-page PDF lookbook from `campaign_copy.csv`.
- Runs automated **pixel-level palette adherence, WCAG AA contrast (`>= 4.5:1`), and text-overflow checks** (`compliance_report.json`).
- **Verified:** 6/6 automated tests passing (`python3 test_brand_production.py`).

### 3. [Shopify Orders -> Print-Ready PDF -> Lulu Print API Pipeline](./shopify-to-lulu-pdf/)
**Business outcome:** Zero manual formatting or order re-keying for personalized print-on-demand books.
- Atomic SQLite order ledger skips duplicate Shopify webhook replays.
- Generates 32-page 8.5×11" interior PDFs (with 0.125" bleed) and spine-calculated wraparound cover PDFs, builds Lulu sandbox print-job payloads, logs structured failure alerts without crashing, and maps Lulu `SHIPPED` events back to Shopify tracking.
- **Verified:** 9/9 automated tests passing (`python3 test_pipeline.py`).

### 4. [Idempotent Shopify HMAC Webhook Receiver](./shopify-hmac-webhook/)
**Business outcome:** Stop Shopify webhook retries from double-charging, double-fulfilling, or silently dropping orders during downstream outages.
- Verifies `X-Shopify-Hmac-Sha256`, deduplicates retries via `X-Shopify-Webhook-Id`, normalizes orders to CSV, and queues failed downstream writes with exponential backoff and dead-letter receipts.
- **Verified:** 6/6 automated tests passing (`python3 test_shopify_webhook.py`), Python standard library only.

### 5. [n8n Missed-Call Text-Back & Stop-on-Reply Workflow](./n8n-missed-call-textback/)
**Business outcome:** Catch every missed inbound call within seconds and stop follow-ups automatically the moment a lead replies or books.
- Importable 15-node n8n JSON covering missed-call filtering, English/Spanish Twilio SMS text-back, Google Sheets lead logging, summary webhook, and a conditional 48-hour follow-up that halts on reply/booking.

### 6. [Manufacturing Internal Operations Pilot](./manufacturing-pilot/)
**Business outcome:** Replace scattered spreadsheets and WhatsApp follow-ups with one internal dashboard for quotations, POs, advances, and work orders.
- Single-file web app with 5 KPI cards, automatic pending-action flags, quotation ageing badges (green/amber/red), customer document vault, PO/proforma/advance workflow, work orders gated on confirmed POs, and Admin/Sales/Accounts/Production role switching.

### 7. [TradingView Pine Script v6 Strategy & Webhook Alert Receiver](https://github.com/zelfinberg-cloud/tradingview-pinescript-webhook-demo)
**Business outcome:** Non-repainting TradingView strategy alerts routed cleanly to Telegram, Discord, or broker APIs with zero duplicate triggers.
- Standalone public repo with Pine Script v6 session-breakout strategy + idempotent Python webhook receiver (13/13 automated tests passing).

---

## Need a Custom Build or Fixed-Price Pilot?
I build fixed-scope automation pipelines, internal tools, API/webhook integrations, and data migrations—always starting with a working proof-of-concept.

- **Contact:** Elphinstone — `zelfinberg@gmail.com`
