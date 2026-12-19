#!/usr/bin/env python3
"""Automated test suite for MS Access -> SQL Server migration demo."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from migrate_access_to_sqlserver import run_migration

DEMO_DIR = Path(__file__).resolve().parent
SAMPLE_DIR = DEMO_DIR / "sample_access_export"


class TestAccessToSqlServerMigration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.out_dir = Path(self.tmpdir.name) / "output"
        self.summary = run_migration(SAMPLE_DIR, self.out_dir)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_tsql_schema_and_views_generated(self) -> None:
        tsql = (self.out_dir / "schema_and_views.sql").read_text(encoding="utf-8")
        for expected in (
            "CREATE TABLE dbo.Customers",
            "CREATE TABLE dbo.Orders",
            "CREATE TABLE dbo.OrderItems",
            "FOREIGN KEY (CustomerID) REFERENCES dbo.Customers(CustomerID)",
            "CREATE VIEW dbo.vw_MonthlyCustomerRevenue",
            "CREATE VIEW dbo.vw_OrderFulfillmentSummary",
        ):
            self.assertIn(expected, tsql)

    def test_row_counts_reconciled(self) -> None:
        self.assertEqual(self.summary["status"], "PASS")
        by_table = {t["table"]: t for t in self.summary["tables"]}
        self.assertEqual(by_table["Customers"]["source_rows"], 7)
        self.assertEqual(by_table["Customers"]["target_rows"], 4)
        self.assertEqual(by_table["Customers"]["quarantined_rows"], 3)

        self.assertEqual(by_table["Orders"]["source_rows"], 8)
        self.assertEqual(by_table["Orders"]["target_rows"], 5)
        self.assertEqual(by_table["Orders"]["quarantined_rows"], 3)

        self.assertEqual(by_table["OrderItems"]["source_rows"], 9)
        self.assertEqual(by_table["OrderItems"]["target_rows"], 6)
        self.assertEqual(by_table["OrderItems"]["quarantined_rows"], 3)

        for t in self.summary["tables"]:
            self.assertTrue(t["count_reconciled"])

    def test_sha256_checksums_match_all_tables(self) -> None:
        for t in self.summary["tables"]:
            self.assertTrue(t["checksum_match"], f"Checksum mismatch for {t['table']}")
            self.assertEqual(len(t["target_sha256"]), 64)

    def test_quarantine_catches_all_error_classes(self) -> None:
        reasons = [q["reason"] for q in self.summary["quarantine"]]
        self.assertEqual(len(reasons), 9)
        self.assertTrue(any("Duplicate primary key CustomerID=102" in r for r in reasons))
        self.assertTrue(any("Missing or invalid CustomerID" in r for r in reasons))
        self.assertTrue(any("Unparseable CreatedDate" in r for r in reasons))
        self.assertTrue(any("Orphan foreign key CustomerID='999'" in r for r in reasons))
        self.assertTrue(any("Invalid non-positive Quantity='-3'" in r for r in reasons))
        self.assertTrue(any("Orphan foreign key OrderID='5999'" in r for r in reasons))

    def test_idempotent_rerun_produces_identical_checksums(self) -> None:
        second_run = run_migration(SAMPLE_DIR, self.out_dir)
        self.assertEqual(second_run["totals"], self.summary["totals"])
        for t1, t2 in zip(self.summary["tables"], second_run["tables"]):
            self.assertEqual(t1["target_rows"], t2["target_rows"])
            self.assertEqual(t1["target_sha256"], t2["target_sha256"])

    def test_rebuilt_management_report_aggregates_accurately(self) -> None:
        report = self.summary["rebuilt_management_report"]
        by_key = {(r["order_month"], r["customer_id"]): r["merchandise_revenue"] for r in report}
        self.assertEqual(by_key[("2025-01", 101)], 1875.00)
        self.assertEqual(by_key[("2025-01", 102)], 1280.00)
        self.assertEqual(by_key[("2025-02", 101)], 870.00)
        self.assertEqual(by_key[("2025-03", 104)], 600.00)
        self.assertEqual(len(report), 4)

    def test_html_and_json_reports_written(self) -> None:
        json_data = json.loads((self.out_dir / "validation_summary.json").read_text(encoding="utf-8"))
        html_text = (self.out_dir / "validation_report.html").read_text(encoding="utf-8")
        self.assertEqual(json_data["status"], "PASS")
        self.assertIn("MS Access &rarr; SQL Server Migration Validation Report", html_text)
        self.assertIn("dbo.vw_MonthlyCustomerRevenue", html_text)
        self.assertIn("Apex Industrial Components", html_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
