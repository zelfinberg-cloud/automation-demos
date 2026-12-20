-- Shared PostgreSQL 16 schema for Phase 1 + clean drop-in hooks for Phases 2-3
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS firms (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    domain          TEXT NOT NULL UNIQUE,
    firm_name       TEXT,
    gbp_place_id    TEXT,
    gbp_rating      NUMERIC(2,1),
    gbp_review_cnt  INTEGER,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS audit_runs (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    firm_id             UUID NOT NULL REFERENCES firms(id) ON DELETE CASCADE,
    report_slug         TEXT NOT NULL UNIQUE,
    source              TEXT NOT NULL CHECK (source IN ('inbound_live', 'batch_phase2')),
    status              TEXT NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'failed')),
    requested_url       TEXT NOT NULL,
    perf_score          INTEGER CHECK (perf_score BETWEEN 0 AND 100),
    a11y_score          INTEGER CHECK (a11y_score BETWEEN 0 AND 100),
    bp_score            INTEGER CHECK (bp_score BETWEEN 0 AND 100),
    seo_score           INTEGER CHECK (seo_score BETWEEN 0 AND 100),
    lcp_ms              NUMERIC(10,2),
    tbt_ms              NUMERIC(10,2),
    cls                 NUMERIC(6,4),
    wcag_violations     JSONB NOT NULL DEFAULT '[]'::jsonb,
    vendor_flags        JSONB NOT NULL DEFAULT '{}'::jsonb,
    pdf_path            TEXT,
    alert_triggered     BOOLEAN NOT NULL DEFAULT FALSE,
    completed_at        TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Supports fast 7-day cache TTL lookup for batch jobs while inbound_live forces fresh scans
CREATE INDEX IF NOT EXISTS idx_audit_runs_firm_completed
    ON audit_runs (firm_id, completed_at DESC)
    WHERE status = 'completed';

CREATE TABLE IF NOT EXISTS inbound_leads (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    firm_id             UUID REFERENCES firms(id) ON DELETE SET NULL,
    audit_run_id        UUID REFERENCES audit_runs(id) ON DELETE SET NULL,
    channel             TEXT NOT NULL CHECK (channel IN ('web_form', 'module1', 'calendly', 'callrail')),
    contact_name        TEXT,
    contact_email       TEXT,
    contact_phone       TEXT,
    sms_consent         BOOLEAN NOT NULL DEFAULT FALSE,
    prospect_reply      TEXT,
    founder_dossier     JSONB,
    resend_message_id   TEXT,
    twilio_sid          TEXT,
    sla_ms              INTEGER,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Phase 2-3 extension tables drop in cleanly referencing firms(id):
--   ads_snapshots (firm_id FK -> firms.id)
--   contacts (firm_id FK -> firms.id)
--   ai_citation_sweeps (firm_id FK -> firms.id)
