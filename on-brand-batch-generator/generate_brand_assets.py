#!/usr/bin/env python3
"""
On-Brand Batch Asset Generator & Automated Brand Compliance Auditor.

Takes a structured brand_kit.json (exact hex palette, typography scale, safe margins,
WCAG AA contrast threshold) and campaign_copy.csv, then:
  1. Batch-generates channel-ready PNGs (LinkedIn 1200x627, Instagram 1080x1080,
     Ebook Cover 1000x1400) with deterministic brand lockups and safe zones.
  2. Compiles a multi-page PDF lookbook (brand_lookbook.pdf).
  3. Runs an automated Brand Compliance Audit (compliance_report.json) verifying:
       - Palette adherence (declared colors + pixel-level check against brand palette)
       - WCAG AA contrast ratio (>= 4.5:1) for headline and CTA elements
       - Text bounding-box overflow inside safe margins

Usage:
  python3 generate_brand_assets.py --brand brand_kit.json --copy campaign_copy.csv --output output
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont


FORMAT_SIZES: dict[str, tuple[int, int]] = {
    "linkedin_card": (1200, 627),
    "instagram_square": (1080, 1080),
    "ebook_cover": (1000, 1400),
}

FONT_BOLD_CANDIDATES = (
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)
FONT_REG_CANDIDATES = (
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)


def load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = FONT_BOLD_CANDIDATES if bold else FONT_REG_CANDIDATES
    for path in candidates:
        if Path(path).exists():
            return ImageFont.truetype(path, size=size)
    return ImageFont.load_default()


def hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    cleaned = hex_color.strip().lstrip("#")
    if len(cleaned) != 6:
        raise ValueError(f"Invalid hex color: {hex_color}")
    return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))


def relative_luminance(rgb: tuple[int, int, int]) -> float:
    def channel(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast_ratio(hex1: str, hex2: str) -> float:
    l1 = relative_luminance(hex_to_rgb(hex1))
    l2 = relative_luminance(hex_to_rgb(hex2))
    bright, dark = max(l1, l2), min(l1, l2)
    return round((bright + 0.05) / (dark + 0.05), 2)


def _point_to_segment_dist_sq(
    p: tuple[int, int, int], a: tuple[int, int, int], b: tuple[int, int, int]
) -> float:
    """Squared Euclidean distance in RGB space from pixel p to segment a--b (handles font anti-aliasing)."""
    ab = (b[0] - a[0], b[1] - a[1], b[2] - a[2])
    ap = (p[0] - a[0], p[1] - a[1], p[2] - a[2])
    ab_len_sq = ab[0] * ab[0] + ab[1] * ab[1] + ab[2] * ab[2]
    if ab_len_sq == 0:
        return float(ap[0] * ap[0] + ap[1] * ap[1] + ap[2] * ap[2])
    t = max(0.0, min(1.0, (ap[0] * ab[0] + ap[1] * ab[1] + ap[2] * ab[2]) / ab_len_sq))
    proj = (a[0] + t * ab[0], a[1] + t * ab[1], a[2] + t * ab[2])
    return (p[0] - proj[0]) ** 2 + (p[1] - proj[1]) ** 2 + (p[2] - proj[2]) ** 2


def audit_image_palette(img: Image.Image, approved_hexes: list[str], tolerance: float = 18.0) -> dict[str, Any]:
    """Sample rendered pixels and verify they lie on approved palette colors or anti-aliased blends."""
    approved_rgbs = [hex_to_rgb(h) for h in approved_hexes]
    tol_sq = tolerance * tolerance

    # Downsample slightly for fast deterministic audit while checking all regions
    sample = img.convert("RGB")
    w, h = sample.size
    step = max(1, min(w, h) // 160)
    pixels = sample.load()

    total = 0
    off_brand = 0
    for y in range(0, h, step):
        for x in range(0, w, step):
            px = pixels[x, y]
            total += 1
            matched = False
            for c in approved_rgbs:
                if (px[0] - c[0]) ** 2 + (px[1] - c[1]) ** 2 + (px[2] - c[2]) ** 2 <= tol_sq:
                    matched = True
                    break
            if not matched:
                # Allow anti-aliased edge interpolation strictly between pairs of approved colors
                for i in range(len(approved_rgbs)):
                    for j in range(i + 1, len(approved_rgbs)):
                        if _point_to_segment_dist_sq(px, approved_rgbs[i], approved_rgbs[j]) <= tol_sq:
                            matched = True
                            break
                    if matched:
                        break
            if not matched:
                off_brand += 1

    off_brand_pct = round((off_brand / max(1, total)) * 100.0, 2)
    return {
        "sampled_pixels": total,
        "off_brand_pixels": off_brand,
        "off_brand_pct": off_brand_pct,
        "pixel_palette_pass": off_brand_pct <= 0.5,
    }


def wrap_text(draw: ImageDraw.ImageDraw, text: str, font: Any, max_width: int) -> list[str]:
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        candidate = f"{current} {word}"
        bbox = draw.textbbox((0, 0), candidate, font=font)
        if (bbox[2] - bbox[0]) <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def generate_asset(
    row: dict[str, str],
    brand: dict[str, Any],
    output_dir: Path,
    override_colors: dict[str, str] | None = None,
) -> tuple[Image.Image, dict[str, Any]]:
    asset_id = row["asset_id"].strip()
    fmt = row["format"].strip()
    if fmt not in FORMAT_SIZES:
        raise ValueError(f"Unsupported format: {fmt}")

    width, height = FORMAT_SIZES[fmt]
    margin = int(min(width, height) * float(brand.get("safe_margin_ratio", 0.08)))
    content_width = width - (2 * margin)

    palette = brand["palette"]
    approved_hexes = [v.upper() for v in palette.values()]
    theme = row.get("theme", "light").strip().lower()

    if theme == "dark":
        bg_hex = palette["primary"]
        headline_hex = palette["text_inverse"]
        body_hex = palette["surface"]
        eyebrow_hex = palette["surface"]
    else:
        bg_hex = palette["surface"]
        headline_hex = palette["text_primary"]
        body_hex = palette["muted"]
        eyebrow_hex = palette["accent"]

    accent_hex = palette["accent"]
    cta_text_hex = palette["text_inverse"]

    if override_colors:
        bg_hex = override_colors.get("bg_hex", bg_hex)
        headline_hex = override_colors.get("headline_hex", headline_hex)
        body_hex = override_colors.get("body_hex", body_hex)
        accent_hex = override_colors.get("accent_hex", accent_hex)

    # Scale typography cleanly for smaller/taller formats
    scale = 0.88 if fmt == "linkedin_card" else 1.0
    typo = brand["typography"]
    font_brand = load_font(int(typo["eyebrow_px"] * scale), bold=True)
    font_eyebrow = load_font(int(typo["eyebrow_px"] * scale), bold=True)
    font_headline = load_font(int(typo["headline_px"] * scale), bold=True)
    font_body = load_font(int(typo["body_px"] * scale), bold=False)
    font_cta = load_font(int(typo["cta_px"] * scale), bold=True)

    img = Image.new("RGB", (width, height), hex_to_rgb(bg_hex))
    draw = ImageDraw.Draw(img)

    # Top accent bar (within brand palette)
    bar_h = max(10, int(height * 0.015))
    draw.rectangle([(0, 0), (width, bar_h)], fill=hex_to_rgb(accent_hex))

    # Brand lockup header
    cursor_y = margin + bar_h
    lockup_text = brand["brand_name"].upper()
    draw.rectangle([(margin, cursor_y + 4), (margin + 18, cursor_y + 22)], fill=hex_to_rgb(accent_hex))
    draw.text((margin + 30, cursor_y), lockup_text, font=font_brand, fill=hex_to_rgb(headline_hex))

    # Eyebrow label
    cursor_y += int(64 * scale)
    eyebrow = row.get("eyebrow", "").strip().upper()
    draw.text((margin, cursor_y), eyebrow, font=font_eyebrow, fill=hex_to_rgb(eyebrow_hex))
    cursor_y += int(46 * scale)

    # Headline
    headline_lines = wrap_text(draw, row.get("headline", "").strip(), font_headline, content_width)
    line_gap_h = int(typo["headline_px"] * scale * 1.18)
    for line in headline_lines:
        draw.text((margin, cursor_y), line, font=font_headline, fill=hex_to_rgb(headline_hex))
        cursor_y += line_gap_h

    cursor_y += int(20 * scale)

    # Body copy
    body_lines = wrap_text(draw, row.get("body", "").strip(), font_body, content_width)
    line_gap_b = int(typo["body_px"] * scale * 1.38)
    for line in body_lines:
        draw.text((margin, cursor_y), line, font=font_body, fill=hex_to_rgb(body_hex))
        cursor_y += line_gap_b

    # Footer CTA button inside bottom safe zone
    cta_text = row.get("cta", "Learn more").strip()
    cta_bbox = draw.textbbox((0, 0), cta_text, font=font_cta)
    cta_w = (cta_bbox[2] - cta_bbox[0]) + 56
    cta_h = (cta_bbox[3] - cta_bbox[1]) + 32
    cta_top = height - margin - cta_h

    overflow_detected = (cursor_y + 16) > cta_top

    draw.rounded_rectangle(
        [(margin, cta_top), (margin + cta_w, cta_top + cta_h)],
        radius=10,
        fill=hex_to_rgb(accent_hex),
    )
    draw.text((margin + 28, cta_top + 14), cta_text, font=font_cta, fill=hex_to_rgb(cta_text_hex))

    # Save PNG
    png_path = output_dir / f"{asset_id}.png"
    img.save(png_path, format="PNG")

    # Automated Compliance Audit
    used_colors = [bg_hex.upper(), headline_hex.upper(), body_hex.upper(), accent_hex.upper(), cta_text_hex.upper()]
    unapproved_declared = sorted({c for c in used_colors if c not in approved_hexes})
    pixel_audit = audit_image_palette(img, approved_hexes)
    palette_pass = (len(unapproved_declared) == 0) and pixel_audit["pixel_palette_pass"]

    min_contrast = float(brand.get("wcag_min_contrast", 4.5))
    headline_contrast = contrast_ratio(headline_hex, bg_hex)
    body_contrast = contrast_ratio(body_hex, bg_hex)
    cta_contrast = contrast_ratio(cta_text_hex, accent_hex)
    contrast_pass = (
        headline_contrast >= min_contrast
        and body_contrast >= min_contrast
        and cta_contrast >= min_contrast
    )

    overflow_pass = not overflow_detected
    overall_pass = palette_pass and contrast_pass and overflow_pass

    audit = {
        "asset_id": asset_id,
        "format": fmt,
        "dimensions": f"{width}x{height}",
        "file": png_path.name,
        "palette_audit": {
            "declared_colors": used_colors,
            "unapproved_declared": unapproved_declared,
            **pixel_audit,
            "pass": palette_pass,
        },
        "contrast_audit": {
            "wcag_min": min_contrast,
            "headline_ratio": headline_contrast,
            "body_ratio": body_contrast,
            "cta_ratio": cta_contrast,
            "pass": contrast_pass,
        },
        "layout_audit": {
            "content_end_y": cursor_y,
            "safe_cta_top_y": cta_top,
            "overflow_detected": overflow_detected,
            "pass": overflow_pass,
        },
        "overall_pass": overall_pass,
    }
    return img, audit


def run_batch(
    brand_path: Path,
    copy_path: Path,
    output_dir: Path,
    override_colors: dict[str, str] | None = None,
) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    brand = json.loads(brand_path.read_text(encoding="utf-8"))
    with copy_path.open("r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))

    images: list[Image.Image] = []
    audits: list[dict[str, Any]] = []
    for row in rows:
        img, audit = generate_asset(row, brand, output_dir, override_colors=override_colors)
        images.append(img.convert("RGB"))
        audits.append(audit)

    # Compile multi-page PDF lookbook
    pdf_path = output_dir / "brand_lookbook.pdf"
    if images:
        images[0].save(
            pdf_path,
            format="PDF",
            save_all=True,
            append_images=images[1:],
            resolution=150.0,
        )

    passed = sum(1 for a in audits if a["overall_pass"])
    report = {
        "brand_name": brand["brand_name"],
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "status": "PASS" if passed == len(audits) else "FAIL",
        "total_assets": len(audits),
        "passed_assets": passed,
        "failed_assets": len(audits) - passed,
        "lookbook_pdf": pdf_path.name,
        "assets": audits,
    }
    (output_dir / "compliance_report.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="On-brand batch asset generator + compliance auditor")
    parser.add_argument("--brand", default="brand_kit.json")
    parser.add_argument("--copy", default="campaign_copy.csv")
    parser.add_argument("--output", default="output")
    args = parser.parse_args()

    report = run_batch(Path(args.brand), Path(args.copy), Path(args.output))
    print(f"Compliance status: {report['status']} ({report['passed_assets']}/{report['total_assets']} passed)")
    print(f"Lookbook PDF: {Path(args.output) / report['lookbook_pdf']}")


if __name__ == "__main__":
    main()
