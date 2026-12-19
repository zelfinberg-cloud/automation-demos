#!/usr/bin/env python3
"""Automated test suite for On-Brand Batch Asset Generator & Compliance Auditor."""
from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from generate_brand_assets import FORMAT_SIZES, run_batch

DEMO_DIR = Path(__file__).resolve().parent
BRAND_JSON = DEMO_DIR / "brand_kit.json"
COPY_CSV = DEMO_DIR / "campaign_copy.csv"


class TestBrandProductionSystem(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.out_dir = Path(self.tmpdir.name) / "output"
        self.report = run_batch(BRAND_JSON, COPY_CSV, self.out_dir)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_all_five_assets_generated_with_exact_dimensions(self) -> None:
        self.assertEqual(self.report["total_assets"], 5)
        for asset in self.report["assets"]:
            png_path = self.out_dir / asset["file"]
            self.assertTrue(png_path.exists(), f"Missing {png_path}")
            with Image.open(png_path) as im:
                self.assertEqual(im.size, FORMAT_SIZES[asset["format"]])

    def test_multipage_lookbook_pdf_generated(self) -> None:
        pdf_path = self.out_dir / self.report["lookbook_pdf"]
        self.assertTrue(pdf_path.exists())
        raw = pdf_path.read_bytes()
        self.assertTrue(raw.startswith(b"%PDF-"))
        self.assertGreater(len(raw), 10_000)

    def test_all_five_assets_pass_compliance_audit(self) -> None:
        self.assertEqual(self.report["status"], "PASS")
        self.assertEqual(self.report["passed_assets"], 5)
        self.assertEqual(self.report["failed_assets"], 0)
        for asset in self.report["assets"]:
            self.assertTrue(asset["palette_audit"]["pass"], f"Palette failed: {asset['asset_id']}")
            self.assertTrue(asset["contrast_audit"]["pass"], f"Contrast failed: {asset['asset_id']}")
            self.assertTrue(asset["layout_audit"]["pass"], f"Overflow failed: {asset['asset_id']}")
            self.assertTrue(asset["overall_pass"])

    def test_off_brand_color_is_caught_and_flagged(self) -> None:
        bad_dir = Path(self.tmpdir.name) / "bad_palette"
        bad_report = run_batch(
            BRAND_JSON,
            COPY_CSV,
            bad_dir,
            override_colors={"bg_hex": "#FF00FF"},
        )
        self.assertEqual(bad_report["status"], "FAIL")
        self.assertEqual(bad_report["failed_assets"], 5)
        for asset in bad_report["assets"]:
            self.assertFalse(asset["palette_audit"]["pass"])
            self.assertIn("#FF00FF", asset["palette_audit"]["unapproved_declared"])
            self.assertFalse(asset["palette_audit"]["pixel_palette_pass"])
            self.assertFalse(asset["overall_pass"])

    def test_low_contrast_text_is_caught_by_wcag_auditor(self) -> None:
        low_dir = Path(self.tmpdir.name) / "low_contrast"
        low_report = run_batch(
            BRAND_JSON,
            COPY_CSV,
            low_dir,
            override_colors={"bg_hex": "#F8FAFC", "headline_hex": "#CBD5E1"},
        )
        self.assertEqual(low_report["status"], "FAIL")
        for asset in low_report["assets"]:
            self.assertFalse(asset["contrast_audit"]["pass"])
            self.assertLess(asset["contrast_audit"]["headline_ratio"], 4.5)

    def test_text_overflow_is_caught_by_layout_auditor(self) -> None:
        overflow_csv = Path(self.tmpdir.name) / "overflow.csv"
        with overflow_csv.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(
                f, fieldnames=["asset_id", "format", "theme", "eyebrow", "headline", "body", "cta"]
            )
            writer.writeheader()
            writer.writerow(
                {
                    "asset_id": "overflow_test",
                    "format": "linkedin_card",
                    "theme": "light",
                    "eyebrow": "OVERFLOW TEST",
                    "headline": "This headline is deliberately way too long for a compact LinkedIn card layout",
                    "body": " ".join(["Overflowing body copy sentence."] * 25),
                    "cta": "Read more",
                }
            )
        overflow_dir = Path(self.tmpdir.name) / "overflow_out"
        ov_report = run_batch(BRAND_JSON, overflow_csv, overflow_dir)
        self.assertEqual(ov_report["status"], "FAIL")
        self.assertTrue(ov_report["assets"][0]["layout_audit"]["overflow_detected"])
        self.assertFalse(ov_report["assets"][0]["layout_audit"]["pass"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
