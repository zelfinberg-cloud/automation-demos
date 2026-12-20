# Docker + Self-Hosted n8n + Website Audit Microservice (Phase 1 PoC)

A working, test-verified Phase 1 reference implementation for an isolated Ubuntu 24.04 VPS website audit & sub-60-second inbound speed-to-lead stack.

## What's Inside

- **`docker-compose.yml`** — Isolated `cq_net` bridge network, all services bound strictly to `127.0.0.1` (zero conflict with existing host ports `80`/`443`), strict `mem_limit` ceilings totaling **5.0 GB** (`postgres` 768M, `redis` 256M, `n8n` 1024M, `audit-api` 512M, `audit-worker` 2560M + `shm_size: "1gb"`, non-root user, `--disable-dev-shm-usage`, 2-context cap, 50-job worker recycle).
- **`nginx-vhosts.conf`** — Non-disruptive TLS virtual-host proxy blocks for `audit.*` and `n8n.*` designed to sit alongside existing production apps after inspecting `ss -tulpn`.
- **`schema.sql`** — Normalized PostgreSQL 16 schema (`firms`, `audit_runs`, `inbound_leads`) with a 7-day completed-audit cache index and clean FK extension points for Phases 2–3 (`ads_snapshots`, `contacts`, `ai_citation_sweeps`).
- **`audit_service.py`** — Runnable Python 3 microservice core implementing:
  - **SSRF hardening**: `http://`/`https://` only + DNS resolution + strict private/loopback/link-local/reserved IPv4 & IPv6 CIDR rejection (returns HTTP `400`).
  - **Sliding-window IP rate limiter**: 3 scans/IP/hour (HTTP `429` on 4th).
  - **Priority queue + RAM guardrail**: `high` inbound jobs strictly preempt `low` batch jobs; `low` batch pauses automatically if free host RAM drops under `1.5 GB`.
  - **Daily API spend circuit breakers** for DataForSEO, Gemini, and Twilio.
  - **Legacy legal vendor, accessibility overlay & pre-consent tracker detector** (FindLaw, Scorpion, Justia, Elementor; accessiBe, UserWay, AudioEye; Hotjar, Clarity, ApexChat, Ngage, Meta/TikTok pixels).
  - **Branded HTML scorecard renderer** (`sample_scorecard.html`) comparing metrics against `100/100/100/100` + instant phone alert flag when mobile performance < `60`.
  - **HMAC-verified inbound webhook** with strict `sms_consent === true` Twilio gate.
- **`n8n-speed-to-lead-router.json`** — Importable n8n workflow for Module 5 parallel routing.
- **`test_audit_service.py`** — 8 automated unit tests covering SSRF, rate limiting, priority preemption, RAM pause, spend breakers, vendor detection, scorecard alert, HMAC/SMS consent, and Docker memory/port isolation.

## Run Tests Locally

```bash
python3 test_audit_service.py
```
