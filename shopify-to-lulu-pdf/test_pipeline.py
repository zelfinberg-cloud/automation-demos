#!/usr/bin/env python3
"""Automated tests for pipeline.py. Run: python -m unittest -v test_pipeline"""
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import pipeline  # noqa: E402

SAMPLE_A = HERE / "samples" / "shopify_orders_paid_option_a.json"
ORDER_ID = "5678901234567"


def pdfinfo(path: Path) -> str:
    out = subprocess.run(["pdfinfo", "-box", str(path)], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return out.stdout


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="carla_demo_"))
        self.raw = SAMPLE_A.read_bytes()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_order(self, raw=None, webhook_id="wh_test_0001", **kw):
        return pipeline.process_webhook(raw if raw is not None else self.raw, webhook_id, self.tmp, **kw)

    def ledger_rows(self, sql, *args):
        db = sqlite3.connect(self.tmp / "ledger.sqlite")
        try:
            return db.execute(sql, args).fetchall()
        finally:
            db.close()

    def alerts(self):
        f = self.tmp / "alerts" / "alerts.jsonl"
        return [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []

    # 1. happy path
    def test_valid_order_generates_pdfs_payload_and_audit(self):
        res = self.run_order()
        self.assertEqual(res["result"], "dry_run_prepared", res)
        odir = self.tmp / "orders" / ORDER_ID
        interior, cover = odir / "interior.pdf", odir / "cover.pdf"
        for p in (interior, cover):
            self.assertTrue(p.exists() and p.stat().st_size > 1000, p)
            self.assertTrue(p.read_bytes().startswith(b"%PDF-"), p)

        info_i = pdfinfo(interior)
        self.assertIn("Pages:           32", info_i)
        self.assertIn("Page size:       630 x 810 pts", info_i)          # 8.75 x 11.25 in incl. bleed
        self.assertIn("TrimBox:             9.00     9.00   621.00   801.00", info_i)  # 8.5 x 11 trim
        info_c = pdfinfo(cover)
        self.assertIn("Pages:           1", info_c)
        self.assertIn("Page size:       1251.51 x 810 pts", info_c)      # back + spine + front + bleed

        # render check with pdftoppm
        png_base = self.tmp / "render"
        subprocess.run(["pdftoppm", "-png", "-r", "40", "-f", "1", "-l", "1", str(interior), str(png_base)], check=True)
        self.assertTrue(list(self.tmp.glob("render*.png")))
        text = subprocess.run(["pdftotext", str(interior), "-"], capture_output=True, text=True).stdout
        self.assertIn("This Coloring Book", text)
        self.assertIn("Belongs to", text)
        self.assertIn("Mia", text)

        payload = json.loads((odir / "lulu_print_job_request.json").read_text())
        self.assertEqual(pipeline.validate_lulu_payload(payload), [])
        self.assertEqual(payload["external_id"], ORDER_ID)
        li = payload["line_items"][0]
        self.assertEqual(li["pod_package_id"], "0850X1100.BW.STD.PB.060UW444.MXX")
        self.assertTrue(li["interior"]["source_url"].endswith(f"/{ORDER_ID}/interior.pdf"))
        self.assertTrue(li["cover"]["source_url"].endswith(f"/{ORDER_ID}/cover.pdf"))
        self.assertEqual(li["interior"]["source_md5sum"], pipeline.md5_of(interior))
        self.assertEqual(payload["shipping_address"]["country_code"], "US")
        self.assertEqual(payload["shipping_address"]["postcode"], "97477")
        meta = json.loads((odir / "lulu_request_meta.json").read_text())
        self.assertEqual(meta["url"], "https://api.sandbox.lulu.com/print-jobs/")

        audit = json.loads((odir / "audit.json").read_text())
        self.assertEqual(audit["status"], "submitted")
        self.assertEqual(audit["preflight"]["result"], "pass")
        row = self.ledger_rows("SELECT status, lulu_job_id, child_name FROM orders WHERE order_id=?", ORDER_ID)[0]
        self.assertEqual(row, ("submitted", f"dryrun-{ORDER_ID}", "Mia"))
        events = [r[0] for r in self.ledger_rows("SELECT event FROM audit WHERE order_id=? ORDER BY id", ORDER_ID)]
        for e in ("claimed", "pdfs_generated", "preflight_passed", "lulu_dry_run_prepared"):
            self.assertIn(e, events)
        self.assertEqual(self.alerts(), [])

    # 2. duplicate protection
    def test_duplicate_webhook_and_order_are_skipped(self):
        first = self.run_order(webhook_id="wh_dup_1")
        self.assertEqual(first["result"], "dry_run_prepared")
        interior = self.tmp / "orders" / ORDER_ID / "interior.pdf"
        mtime = interior.stat().st_mtime_ns

        replay_same_webhook = self.run_order(webhook_id="wh_dup_1")
        self.assertEqual(replay_same_webhook["result"], "skipped_duplicate")
        self.assertEqual(replay_same_webhook["reason"], "duplicate_webhook_id")

        replay_new_webhook_same_order = self.run_order(webhook_id="wh_dup_2")
        self.assertEqual(replay_new_webhook_same_order["result"], "skipped_duplicate")
        self.assertEqual(replay_new_webhook_same_order["reason"], "duplicate_order_id_status_submitted")

        self.assertEqual(interior.stat().st_mtime_ns, mtime, "duplicate must not regenerate files")
        jobs = self.ledger_rows("SELECT COUNT(*) FROM audit WHERE order_id=? AND event LIKE 'lulu_%prepared'", ORDER_ID)[0][0]
        self.assertEqual(jobs, 1, "exactly one Lulu job per order")
        skipped = self.ledger_rows("SELECT COUNT(*) FROM audit WHERE event='duplicate_skipped'")[0][0]
        self.assertEqual(skipped, 2)
        self.assertEqual(self.alerts(), [])

    # 3a. missing personalization
    def test_missing_child_name_triggers_alert_without_crash(self):
        order = json.loads(self.raw)
        order["id"] = 1111000000001
        order["line_items"][0]["properties"] = [p for p in order["line_items"][0]["properties"] if p["name"] != "Child's Name"]
        res = self.run_order(json.dumps(order).encode(), webhook_id="wh_missing_name")
        self.assertEqual(res["result"], "failed")
        self.assertEqual(res["reason"], "missing_child_name")
        alerts = self.alerts()
        self.assertEqual(len(alerts), 1)
        a = alerts[0]
        self.assertEqual(a["shopify_order_id"], "1111000000001")
        self.assertEqual(a["stage"], "validation")
        self.assertEqual(a["error_code"], "missing_child_name")
        self.assertFalse((self.tmp / "orders" / "1111000000001" / "interior.pdf").exists())
        self.assertFalse((self.tmp / "orders" / "1111000000001" / "lulu_print_job_request.json").exists())

    def test_option_b_without_photo_triggers_alert(self):
        order = json.loads(self.raw)
        order["id"] = 1111000000002
        for p in order["line_items"][0]["properties"]:
            if p["name"] == "Personalization Option":
                p["value"] = "B - customer photos"
        res = self.run_order(json.dumps(order).encode(), webhook_id="wh_b_nophoto")
        self.assertEqual(res["reason"], "missing_photo_upload")
        self.assertEqual(self.alerts()[0]["error_code"], "missing_photo_upload")

    def test_invalid_json_does_not_crash(self):
        res = self.run_order(b"{not json", webhook_id="wh_bad_json")
        self.assertEqual(res["result"], "failed")
        self.assertEqual(self.alerts()[0]["error_code"], "invalid_json")

    # 3b. simulated Lulu API failure
    def test_simulated_lulu_failure_alerts_then_retry_succeeds_once(self):
        res = self.run_order(webhook_id="wh_fail_1", simulate_lulu_failure=True)
        self.assertEqual(res["result"], "failed")
        self.assertEqual(res["reason"], "lulu_submission_failed")
        a = self.alerts()[0]
        self.assertEqual(a["stage"], "lulu_submit")
        self.assertIn("503", a["message"])
        status = self.ledger_rows("SELECT status FROM orders WHERE order_id=?", ORDER_ID)[0][0]
        self.assertEqual(status, "failed")

        retry = self.run_order(webhook_id="wh_fail_1")  # same webhook re-delivered after failure
        self.assertEqual(retry["result"], "dry_run_prepared")
        again = self.run_order(webhook_id="wh_fail_2")
        self.assertEqual(again["result"], "skipped_duplicate")
        jobs = self.ledger_rows("SELECT COUNT(*) FROM audit WHERE order_id=? AND event='lulu_dry_run_prepared'", ORDER_ID)[0][0]
        self.assertEqual(jobs, 1)

    # tracking back to Shopify (stub)
    def test_lulu_shipped_status_builds_shopify_fulfillment_stub(self):
        self.run_order()
        event = {"topic": "PRINT_JOB_STATUS_CHANGED", "data": {
            "external_id": ORDER_ID, "status": {"name": "SHIPPED"},
            "line_items": [{"tracking_id": "9400111899223197428490",
                            "tracking_urls": ["https://tools.usps.com/go/TrackConfirmAction?tLabels=9400111899223197428490"]}]}}
        res = pipeline.handle_lulu_status(pipeline.Ledger(self.tmp / "ledger.sqlite"), event, self.tmp / "alerts")
        self.assertEqual(res["result"], "shipped")
        f = res["shopify_fulfillment_request"]["fulfillment"]
        self.assertEqual(f["tracking_info"]["number"], "9400111899223197428490")
        self.assertTrue(f["notify_customer"])
        self.assertEqual(self.ledger_rows("SELECT status FROM orders WHERE order_id=?", ORDER_ID)[0][0], "shipped")
        # a late duplicate webhook after shipping must still be skipped
        self.assertEqual(self.run_order(webhook_id="wh_after_ship")["result"], "skipped_duplicate")

    def test_lulu_rejected_status_raises_alert(self):
        self.run_order()
        event = {"data": {"external_id": ORDER_ID, "status": {"name": "REJECTED", "message": "cover size mismatch"}}}
        res = pipeline.handle_lulu_status(pipeline.Ledger(self.tmp / "ledger.sqlite"), event, self.tmp / "alerts")
        self.assertEqual(res["result"], "alert")
        self.assertEqual(self.alerts()[0]["error_code"], "lulu_rejected")

    def test_cli_runs(self):
        out = subprocess.run([sys.executable, str(HERE / "pipeline.py"), str(SAMPLE_A), "--webhook-id", "wh_cli",
                              "--out", str(self.tmp)], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["result"], "dry_run_prepared")


if __name__ == "__main__":
    unittest.main(verbosity=2)
