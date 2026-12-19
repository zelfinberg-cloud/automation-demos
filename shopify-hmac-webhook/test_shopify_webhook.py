#!/usr/bin/env python3
"""Tests for shopify_webhook_demo.py (stdlib unittest; spins up a real local HTTP server)."""
import csv
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from shopify_webhook_demo import CsvSink, WebhookProcessor, compute_hmac, make_handler, verify_hmac  # noqa: E402

SECRET = "test_shared_secret_do_not_use_in_prod"

SAMPLE_ORDER = {
    "id": 5678901234,
    "name": "#1042",
    "created_at": "2026-12-18T10:15:00-05:00",
    "financial_status": "paid",
    "fulfillment_status": None,
    "currency": "USD",
    "subtotal_price": "120.00",
    "total_tax": "9.60",
    "total_discounts": "0.00",
    "total_price": "129.60",
    "email": "buyer@example.com",
    "customer": {"first_name": "Jamie", "last_name": "Lee", "email": "buyer@example.com"},
    "shipping_address": {"city": "Austin", "country_code": "US"},
    "line_items": [
        {"sku": "MUG-01", "title": "Ceramic Mug", "quantity": 2},
        {"sku": "TEE-BLK-M", "title": "Black Tee", "quantity": 1},
    ],
}


def post(url, body: bytes, headers: dict):
    req = urllib.request.Request(url, data=body, method="POST")
    for k, v in headers.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


class ShopifyWebhookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.csv_path = os.path.join(self.tmp.name, "orders.csv")
        self.db_path = os.path.join(self.tmp.name, "state.sqlite3")
        self.sink = CsvSink(self.csv_path)
        self.proc = WebhookProcessor(SECRET, self.db_path, self.sink, base_backoff_seconds=2.0)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.proc))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/webhooks/shopify"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def headers(self, body: bytes, webhook_id: str, sign_with: str = SECRET):
        return {
            "Content-Type": "application/json",
            "X-Shopify-Hmac-Sha256": compute_hmac(sign_with, body),
            "X-Shopify-Webhook-Id": webhook_id,
            "X-Shopify-Topic": "orders/create",
            "X-Shopify-Shop-Domain": "demo-store.myshopify.com",
        }

    def csv_rows(self):
        if not os.path.exists(self.csv_path):
            return []
        with open(self.csv_path, newline="", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))

    # 1
    def test_valid_signed_webhook_returns_200_and_is_mapped(self):
        body = json.dumps(SAMPLE_ORDER).encode()
        status, resp = post(self.url, body, self.headers(body, "wh-valid-1"))
        self.assertEqual(status, 200)
        self.assertTrue(resp.get("mapped"))
        rows = self.csv_rows()
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["webhook_id"], "wh-valid-1")
        self.assertEqual(r["order_id"], "5678901234")
        self.assertEqual(r["order_name"], "#1042")
        self.assertEqual(r["total_price"], "129.60")
        self.assertEqual(r["customer_name"], "Jamie Lee")
        self.assertEqual(r["fulfillment_status"], "unfulfilled")
        self.assertEqual(r["line_item_count"], "3")
        self.assertEqual(r["line_items_summary"], "MUG-01 x2; TEE-BLK-M x1")
        self.assertEqual(r["shop_domain"], "demo-store.myshopify.com")
        print("  [PASS] valid signed webhook -> 200, mapped to CSV:", {k: r[k] for k in ("order_name", "total_price", "customer_name", "line_items_summary")})

    # 2
    def test_bad_hmac_is_rejected_401(self):
        body = json.dumps(SAMPLE_ORDER).encode()
        status, resp = post(self.url, body, self.headers(body, "wh-bad-1", sign_with="wrong_secret"))
        self.assertEqual(status, 401)
        self.assertEqual(resp.get("error"), "invalid_hmac")
        # tampered body with a signature for the original body
        hdrs = self.headers(body, "wh-bad-2")
        tampered = body.replace(b"129.60", b"1.00")
        status2, _ = post(self.url, tampered, hdrs)
        self.assertEqual(status2, 401)
        # missing header
        hdrs3 = self.headers(body, "wh-bad-3")
        del hdrs3["X-Shopify-Hmac-Sha256"]
        status3, _ = post(self.url, body, hdrs3)
        self.assertEqual(status3, 401)
        self.assertEqual(self.csv_rows(), [])
        self.assertFalse(verify_hmac(SECRET, body, None))
        print("  [PASS] bad HMAC / tampered body / missing header -> 401, nothing written")

    # 3
    def test_duplicate_webhook_id_is_ignored_idempotently(self):
        body = json.dumps(SAMPLE_ORDER).encode()
        s1, r1 = post(self.url, body, self.headers(body, "wh-dup-1"))
        s2, r2 = post(self.url, body, self.headers(body, "wh-dup-1"))
        s3, r3 = post(self.url, body, self.headers(body, "wh-dup-1"))
        self.assertEqual((s1, s2, s3), (200, 200, 200))
        self.assertTrue(r1.get("mapped"))
        self.assertTrue(r2.get("duplicate"))
        self.assertTrue(r3.get("duplicate"))
        self.assertEqual(len(self.csv_rows()), 1)
        print("  [PASS] duplicate X-Shopify-Webhook-Id -> 200 ignored; CSV still has 1 row")

    # 4
    def test_downstream_failure_is_queued_and_receipt_logged(self):
        self.sink.fail_times = 1
        body = json.dumps(SAMPLE_ORDER).encode()
        status, resp = post(self.url, body, self.headers(body, "wh-fail-1"))
        self.assertEqual(status, 200)
        self.assertTrue(resp.get("queued_for_retry"))
        self.assertEqual(self.csv_rows(), [])
        receipts = self.proc.receipts()
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["webhook_id"], "wh-fail-1")
        self.assertEqual(receipts[0]["action"], "queued_for_retry")
        # a Shopify retry of the same failed delivery must not enqueue twice
        _, dup = post(self.url, body, self.headers(body, "wh-fail-1"))
        self.assertTrue(dup.get("duplicate"))
        # not due yet -> backoff respected
        self.assertEqual(self.proc.process_retries()["skipped_not_due"], 1)
        # downstream recovered -> delivered on retry
        stats = self.proc.process_retries(force=True)
        self.assertEqual(stats["delivered"], 1)
        self.assertEqual(len(self.csv_rows()), 1)
        actions = [r["action"] for r in self.proc.receipts()]
        self.assertEqual(actions, ["queued_for_retry", "delivered_on_retry"])
        print("  [PASS] downstream failure -> queued for retry + failure receipt logged; retry delivered once:", actions)

    def test_exponential_backoff_and_dead_letter(self):
        self.sink.fail_times = 99
        body = json.dumps(SAMPLE_ORDER).encode()
        post(self.url, body, self.headers(body, "wh-dead-1"))
        for _ in range(10):
            self.proc.process_retries(force=True)
        receipts = self.proc.receipts()
        self.assertEqual(receipts[-1]["action"], "moved_to_dead_letter")
        self.assertEqual(receipts[-1]["attempt"], 5)
        self.assertEqual([self.proc._backoff(a) for a in (1, 2, 3, 4)], [2.0, 4.0, 8.0, 16.0])
        self.assertEqual(self.csv_rows(), [])
        print("  [PASS] backoff 2s,4s,8s,16s; after 5 attempts -> dead letter, receipt logged")

    def test_missing_webhook_id_returns_400(self):
        body = json.dumps(SAMPLE_ORDER).encode()
        h = self.headers(body, "x")
        del h["X-Shopify-Webhook-Id"]
        status, _ = post(self.url, body, h)
        self.assertEqual(status, 400)
        print("  [PASS] missing X-Shopify-Webhook-Id -> 400")


if __name__ == "__main__":
    unittest.main(verbosity=2)
