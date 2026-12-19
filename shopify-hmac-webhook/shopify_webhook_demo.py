#!/usr/bin/env python3
"""
Shopify webhook receiver demo (Python standard library only).

Features
  * HMAC-SHA256 verification of the X-Shopify-Hmac-Sha256 header (constant-time compare)
  * SQLite idempotency store keyed by X-Shopify-Webhook-Id (Shopify retries are ignored)
  * Payload mapper that writes normalized order records to CSV
  * Durable retry queue with exponential backoff and a failure receipt log
    when the downstream sink fails

Run the HTTP server:
    SHOPIFY_WEBHOOK_SECRET=... python3 shopify_webhook_demo.py --port 8080
Endpoint: POST /webhooks/shopify
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import hmac
import json
import os
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional

ORDER_COLUMNS = [
    "webhook_id", "topic", "shop_domain", "order_id", "order_name", "created_at",
    "financial_status", "fulfillment_status", "currency", "subtotal", "total_tax",
    "total_discounts", "total_price", "customer_email", "customer_name",
    "shipping_city", "shipping_country", "line_item_count", "line_items_summary",
    "received_at",
]


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- security
def compute_hmac(secret: str, raw_body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def verify_hmac(secret: str, raw_body: bytes, header_value: Optional[str]) -> bool:
    if not header_value or not secret:
        return False
    expected = compute_hmac(secret, raw_body)
    return hmac.compare_digest(expected, header_value.strip())


# ---------------------------------------------------------------- mapping
def map_order(payload: dict, headers: dict) -> dict:
    """Normalize a Shopify orders/* payload into a flat record."""
    customer = payload.get("customer") or {}
    shipping = payload.get("shipping_address") or {}
    items = payload.get("line_items") or []
    name = " ".join(x for x in [customer.get("first_name"), customer.get("last_name")] if x)
    summary = "; ".join(
        f"{li.get('sku') or li.get('title', '')} x{li.get('quantity', 0)}" for li in items
    )
    return {
        "webhook_id": headers.get("webhook_id", ""),
        "topic": headers.get("topic", ""),
        "shop_domain": headers.get("shop_domain", ""),
        "order_id": str(payload.get("id", "")),
        "order_name": payload.get("name", ""),
        "created_at": payload.get("created_at", ""),
        "financial_status": payload.get("financial_status") or "",
        "fulfillment_status": payload.get("fulfillment_status") or "unfulfilled",
        "currency": payload.get("currency", ""),
        "subtotal": payload.get("subtotal_price", ""),
        "total_tax": payload.get("total_tax", ""),
        "total_discounts": payload.get("total_discounts", ""),
        "total_price": payload.get("total_price", ""),
        "customer_email": payload.get("email") or customer.get("email") or "",
        "customer_name": name,
        "shipping_city": shipping.get("city", ""),
        "shipping_country": shipping.get("country_code") or shipping.get("country", ""),
        "line_item_count": sum(int(li.get("quantity", 0) or 0) for li in items),
        "line_items_summary": summary,
        "received_at": utcnow_iso(),
    }


class CsvSink:
    """Downstream sink: appends normalized records to a CSV file."""

    def __init__(self, path: str, fail_times: int = 0):
        self.path = path
        self.fail_times = fail_times  # simulate downstream outage for N calls

    def __call__(self, record: dict) -> None:
        if self.fail_times > 0:
            self.fail_times -= 1
            raise IOError("downstream unavailable (simulated)")
        new_file = not os.path.exists(self.path) or os.path.getsize(self.path) == 0
        with open(self.path, "a", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=ORDER_COLUMNS)
            if new_file:
                writer.writeheader()
            writer.writerow({k: record.get(k, "") for k in ORDER_COLUMNS})


# ---------------------------------------------------------------- storage
SCHEMA = """
CREATE TABLE IF NOT EXISTS processed_webhooks (
    webhook_id   TEXT PRIMARY KEY,
    topic        TEXT,
    status       TEXT NOT NULL,          -- processed | queued
    received_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS retry_queue (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    webhook_id      TEXT NOT NULL UNIQUE,
    record_json     TEXT NOT NULL,
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL,
    last_error      TEXT,
    state           TEXT NOT NULL DEFAULT 'pending'   -- pending | done | dead
);
CREATE TABLE IF NOT EXISTS failure_receipts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    webhook_id  TEXT NOT NULL,
    attempt     INTEGER NOT NULL,
    error       TEXT NOT NULL,
    action      TEXT NOT NULL,           -- queued_for_retry | retry_failed | moved_to_dead_letter | delivered_on_retry
    logged_at   TEXT NOT NULL
);
"""


@dataclass
class Result:
    status: int
    body: dict


class WebhookProcessor:
    def __init__(
        self,
        secret: str,
        db_path: str,
        sink: Callable[[dict], None],
        max_attempts: int = 5,
        base_backoff_seconds: float = 2.0,
        clock: Callable[[], float] = time.time,
    ):
        self.secret = secret
        self.db_path = db_path
        self.sink = sink
        self.max_attempts = max_attempts
        self.base_backoff = base_backoff_seconds
        self.clock = clock
        self._lock = threading.Lock()
        with self._connect() as con:
            con.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path, timeout=10)
        con.row_factory = sqlite3.Row
        return con

    def _receipt(self, con, webhook_id: str, attempt: int, error: str, action: str) -> None:
        con.execute(
            "INSERT INTO failure_receipts (webhook_id, attempt, error, action, logged_at) VALUES (?,?,?,?,?)",
            (webhook_id, attempt, error, action, utcnow_iso()),
        )

    def _backoff(self, attempts: int) -> float:
        return self.base_backoff * (2 ** max(0, attempts - 1))

    # ------------------------------------------------ main entry point
    def handle(self, raw_body: bytes, headers: dict) -> Result:
        h = {k.lower(): v for k, v in headers.items()}
        if not verify_hmac(self.secret, raw_body, h.get("x-shopify-hmac-sha256")):
            return Result(401, {"ok": False, "error": "invalid_hmac"})

        webhook_id = (h.get("x-shopify-webhook-id") or "").strip()
        if not webhook_id:
            return Result(400, {"ok": False, "error": "missing_webhook_id"})

        try:
            payload = json.loads(raw_body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("payload is not an object")
        except (ValueError, UnicodeDecodeError) as exc:
            return Result(400, {"ok": False, "error": f"invalid_json: {exc}"})

        meta = {
            "webhook_id": webhook_id,
            "topic": h.get("x-shopify-topic", ""),
            "shop_domain": h.get("x-shopify-shop-domain", ""),
        }
        record = map_order(payload, meta)

        with self._lock, self._connect() as con:
            # Atomic idempotency claim: the PRIMARY KEY rejects duplicates.
            try:
                con.execute(
                    "INSERT INTO processed_webhooks (webhook_id, topic, status, received_at) VALUES (?,?,?,?)",
                    (webhook_id, meta["topic"], "received", utcnow_iso()),
                )
            except sqlite3.IntegrityError:
                row = con.execute(
                    "SELECT status FROM processed_webhooks WHERE webhook_id=?", (webhook_id,)
                ).fetchone()
                return Result(200, {"ok": True, "duplicate": True, "status": row["status"] if row else "unknown"})

            try:
                self.sink(record)
            except Exception as exc:  # downstream failed -> queue for retry
                con.execute(
                    "INSERT INTO retry_queue (webhook_id, record_json, attempts, next_attempt_at, last_error) VALUES (?,?,?,?,?)",
                    (webhook_id, json.dumps(record), 1, self.clock() + self._backoff(1), str(exc)),
                )
                con.execute("UPDATE processed_webhooks SET status='queued' WHERE webhook_id=?", (webhook_id,))
                self._receipt(con, webhook_id, 1, str(exc), "queued_for_retry")
                return Result(200, {"ok": True, "queued_for_retry": True, "order_id": record["order_id"]})

            con.execute("UPDATE processed_webhooks SET status='processed' WHERE webhook_id=?", (webhook_id,))
            return Result(200, {"ok": True, "mapped": True, "order_id": record["order_id"]})

    # ------------------------------------------------ retry worker
    def process_retries(self, force: bool = False) -> dict:
        """Retry due items. Returns counts. Use force=True to ignore backoff (tests/manual)."""
        stats = {"delivered": 0, "failed": 0, "dead": 0, "skipped_not_due": 0}
        now = self.clock()
        with self._lock, self._connect() as con:
            rows = con.execute("SELECT * FROM retry_queue WHERE state='pending' ORDER BY id").fetchall()
            for row in rows:
                if not force and row["next_attempt_at"] > now:
                    stats["skipped_not_due"] += 1
                    continue
                record = json.loads(row["record_json"])
                attempts = row["attempts"] + 1
                try:
                    self.sink(record)
                except Exception as exc:
                    if attempts >= self.max_attempts:
                        con.execute(
                            "UPDATE retry_queue SET attempts=?, last_error=?, state='dead' WHERE id=?",
                            (attempts, str(exc), row["id"]),
                        )
                        self._receipt(con, row["webhook_id"], attempts, str(exc), "moved_to_dead_letter")
                        stats["dead"] += 1
                    else:
                        con.execute(
                            "UPDATE retry_queue SET attempts=?, last_error=?, next_attempt_at=? WHERE id=?",
                            (attempts, str(exc), self.clock() + self._backoff(attempts), row["id"]),
                        )
                        self._receipt(con, row["webhook_id"], attempts, str(exc), "retry_failed")
                        stats["failed"] += 1
                    continue
                con.execute("UPDATE retry_queue SET attempts=?, state='done' WHERE id=?", (attempts, row["id"]))
                con.execute("UPDATE processed_webhooks SET status='processed' WHERE webhook_id=?", (row["webhook_id"],))
                self._receipt(con, row["webhook_id"], attempts, "", "delivered_on_retry")
                stats["delivered"] += 1
        return stats

    def receipts(self) -> list:
        with self._connect() as con:
            return [dict(r) for r in con.execute("SELECT * FROM failure_receipts ORDER BY id")]


# ---------------------------------------------------------------- HTTP
def make_handler(processor: WebhookProcessor):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            if self.path.rstrip("/") != "/webhooks/shopify":
                self._send(404, {"ok": False, "error": "not_found"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            result = processor.handle(raw, dict(self.headers.items()))
            self._send(result.status, result.body)

        def _send(self, status: int, body: dict) -> None:
            data = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt, *args):
            sys.stderr.write("[webhook] " + (fmt % args) + "\n")

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser(description="Shopify webhook receiver demo")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--db", default="webhook_state.sqlite3")
    ap.add_argument("--csv", default="orders_normalized.csv")
    ap.add_argument("--retry-interval", type=float, default=5.0)
    args = ap.parse_args()

    secret = os.environ.get("SHOPIFY_WEBHOOK_SECRET", "")
    if not secret:
        sys.exit("Set SHOPIFY_WEBHOOK_SECRET in the environment.")

    processor = WebhookProcessor(secret, args.db, CsvSink(args.csv))

    def retry_loop():
        while True:
            time.sleep(args.retry_interval)
            stats = processor.process_retries()
            if any(stats[k] for k in ("delivered", "failed", "dead")):
                sys.stderr.write(f"[retry] {stats}\n")

    threading.Thread(target=retry_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", args.port), make_handler(processor))
    print(f"Listening on :{args.port}  POST /webhooks/shopify")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
