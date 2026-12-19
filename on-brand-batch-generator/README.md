# On-Brand Batch Asset Generator & Automated Brand Compliance Auditor

Deterministic design-production demo built for agencies that want **high-volume social, ebook, and campaign assets without AI off-brand drift**.

## What It Demonstrates
- **Single source of truth (`brand_kit.json`)**: Locks exact brand hex palette, typography scale, safe margins, logo lockup, and WCAG AA contrast rules.
- **Batch multi-format rendering**: Reads `campaign_copy.csv` and generates channel-ready PNGs (LinkedIn 1200×627, Instagram 1080×1080, Ebook Cover 1000×1400) plus a compiled multi-page PDF lookbook (`brand_lookbook.pdf`).
- **Automated Brand Compliance Audit (`compliance_report.json`)**:
  - Pixel-level palette adherence check (catches any unapproved hex colors)
  - WCAG AA contrast ratio check (`>= 4.5:1`)
  - Text overflow check against safe margins

## Quickstart
```bash
python3 generate_brand_assets.py --brand brand_kit.json --copy campaign_copy.csv --output output
python3 test_brand_production.py
```
