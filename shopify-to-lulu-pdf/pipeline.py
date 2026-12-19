#!/usr/bin/env python3
"""
Shopify orders/paid -> personalized colouring book PDFs -> Lulu Print API (sandbox) pipeline.

Proof-of-concept for Carla's personalized print-on-demand colouring book automation
(Make community topic 122201). Standard library + reportlab.

Flow per webhook:
  1. (optional) verify Shopify HMAC-SHA256 signature
  2. claim the Shopify order_id in a SQLite ledger (atomic) -> duplicate webhooks/orders are skipped
  3. extract + validate personalization (child name, age/dedication, option A or B) and shipping address
  4. render print-ready interior.pdf (8.5x11 trim + 0.125" bleed, 32 pages) and wraparound cover.pdf
  5. preflight the PDFs (page size, page count, fonts) and build the Lulu print-job payload
  6. submit to Lulu sandbox (dry-run by default; --submit-sandbox does a real POST with sandbox keys)
  7. on any failure: mark the order failed/held and write a structured alert JSON (never crash)

Usage:
  python pipeline.py samples/shopify_orders_paid_option_a.json --webhook-id wh_demo_0001
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import hmac
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from reportlab.lib.colors import Color, black, white
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

HERE = Path(__file__).resolve().parent

# ---------------------------------------------------------------- book specs
PT = 72.0
TRIM_W, TRIM_H = 8.5 * PT, 11.0 * PT
BLEED = 0.125 * PT
PAGE_W, PAGE_H = TRIM_W + 2 * BLEED, TRIM_H + 2 * BLEED   # 8.75 x 11.25 in
INTERIOR_PAGES = 32          # Lulu perfect-bound paperback minimum is 32 pages
SAFE = 0.5 * PT              # body text >= 0.5" inside trim (Lulu file setup guide)
POD_PACKAGE_ID = "0850X1100.BW.STD.PB.060UW444.MXX"  # 8.5x11, B&W, paperback, 60# white, matte
LULU_BASE = {"sandbox": "https://api.sandbox.lulu.com", "production": "https://api.lulu.com"}
MAX_NAME_LEN = 18

FONT_REG, FONT_BOLD = "BookSans", "BookSans-Bold"
pdfmetrics.registerFont(TTFont(FONT_REG, "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"))
pdfmetrics.registerFont(TTFont(FONT_BOLD, "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"))

LIGHT = Color(0.80, 0.80, 0.80)
PALE = Color(0.93, 0.93, 0.93)


class OrderValidationError(Exception):
    def __init__(self, code: str, message: str, stage: str = "validation"):
        super().__init__(message)
        self.code, self.stage = code, stage


class LuluAPIError(Exception):
    def __init__(self, message: str, http_status: int | None = None):
        super().__init__(message)
        self.http_status = http_status


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def spine_width_in(page_count: int) -> float:
    """Lulu perfect-bound paperback spine = pages / 444 + 0.06 in.
    Production should confirm with POST /cover-dimensions/ for the exact package."""
    return page_count / 444.0 + 0.06


# ---------------------------------------------------------------- ledger
SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
  order_id TEXT PRIMARY KEY,
  order_name TEXT,
  status TEXT NOT NULL,            -- processing | submitted | failed | held
  attempts INTEGER NOT NULL DEFAULT 0,
  option TEXT,
  child_name TEXT,
  lulu_job_id TEXT,
  lulu_mode TEXT,
  interior_path TEXT,
  cover_path TEXT,
  payload_path TEXT,
  last_error TEXT,
  tracking_number TEXT,
  tracking_url TEXT,
  shopify_fulfillment TEXT,        -- JSON stub payload written back to Shopify
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS webhooks (
  webhook_id TEXT PRIMARY KEY,
  order_id TEXT NOT NULL,
  received_at TEXT NOT NULL,
  outcome TEXT
);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  order_id TEXT,
  webhook_id TEXT,
  event TEXT NOT NULL,
  detail TEXT
);
"""


class Ledger:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def audit(self, order_id, webhook_id, event, detail=None):
        self.db.execute(
            "INSERT INTO audit (ts, order_id, webhook_id, event, detail) VALUES (?,?,?,?,?)",
            (now_iso(), order_id, webhook_id, event, json.dumps(detail) if detail is not None else None),
        )

    def claim(self, order_id: str, webhook_id: str, order_name: str | None):
        """Atomically claim an order. Returns (claimed: bool, reason, previous_status)."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            seen = self.db.execute("SELECT outcome FROM webhooks WHERE webhook_id=?", (webhook_id,)).fetchone()
            row = self.db.execute("SELECT status FROM orders WHERE order_id=?", (order_id,)).fetchone()
            ts = now_iso()
            if seen is not None and not (row is not None and row["status"] == "failed" and seen["outcome"] == "failed"):
                self.db.execute("COMMIT")
                return False, "duplicate_webhook_id", row["status"] if row else None
            if row is not None and row["status"] in ("processing", "submitted", "held", "shipped"):
                self.db.execute(
                    "INSERT OR IGNORE INTO webhooks (webhook_id, order_id, received_at, outcome) VALUES (?,?,?,?)",
                    (webhook_id, order_id, ts, "skipped_duplicate_order"),
                )
                self.db.execute("COMMIT")
                return False, "duplicate_order_id_status_" + row["status"], row["status"]
            if row is None:
                self.db.execute(
                    "INSERT INTO orders (order_id, order_name, status, attempts, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                    (order_id, order_name, "processing", 1, ts, ts),
                )
                reason = "new_order"
            else:  # previous attempt failed before Lulu accepted -> safe retry
                self.db.execute(
                    "UPDATE orders SET status='processing', attempts=attempts+1, updated_at=? WHERE order_id=?",
                    (ts, order_id),
                )
                reason = "retry_after_failure"
            self.db.execute(
                "INSERT OR REPLACE INTO webhooks (webhook_id, order_id, received_at, outcome) VALUES (?,?,?,?)",
                (webhook_id, order_id, ts, "claimed"),
            )
            self.db.execute("COMMIT")
            return True, reason, row["status"] if row else None
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def update(self, order_id: str, **fields):
        fields["updated_at"] = now_iso()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE orders SET {cols} WHERE order_id=?", (*fields.values(), order_id))

    def webhook_outcome(self, webhook_id: str, outcome: str):
        self.db.execute("UPDATE webhooks SET outcome=? WHERE webhook_id=?", (outcome, webhook_id))

    def get(self, order_id: str):
        r = self.db.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        return dict(r) if r else None

    def count_audit(self, order_id: str, event: str) -> int:
        return self.db.execute(
            "SELECT COUNT(*) FROM audit WHERE order_id=? AND event=?", (order_id, event)
        ).fetchone()[0]


# ---------------------------------------------------------------- Shopify parsing
def verify_shopify_hmac(raw_body: bytes, header_hmac: str, secret: str) -> bool:
    digest = hmac.new(secret.encode(), raw_body, hashlib.sha256).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode(), header_hmac or "")


PROP_ALIASES = {
    "child_name": ["child's name", "childs name", "child name", "kid's name", "name"],
    "child_age": ["child's age", "childs age", "child age", "age"],
    "dedication": ["dedication", "dedication message", "message"],
    "option": ["personalization option", "option", "book option", "personalisation option"],
    "avatar": ["avatar", "avatar options", "character", "_customily-preview", "customily preview"],
    "photo": ["photo", "photo upload", "upload photo", "photos", "_photo_url"],
}


def _props(order: dict) -> dict:
    found = {}
    for li in order.get("line_items", []) or []:
        for p in li.get("properties", []) or []:
            name = str(p.get("name", "")).strip().lower()
            val = p.get("value")
            for key, aliases in PROP_ALIASES.items():
                if name in aliases and key not in found and val not in (None, ""):
                    found[key] = str(val).strip()
    for attr in order.get("note_attributes", []) or []:
        name = str(attr.get("name", "")).strip().lower()
        for key, aliases in PROP_ALIASES.items():
            if name in aliases and key not in found and attr.get("value") not in (None, ""):
                found[key] = str(attr["value"]).strip()
    return found


def _norm_option(v: str | None) -> str | None:
    if not v:
        return None
    s = v.strip().upper()
    if s.startswith("A") or "AVATAR" in s or "CUSTOMILY" in s:
        return "A"
    if s.startswith("B") or "PHOTO" in s:
        return "B"
    return None


def extract_order(order: dict) -> dict:
    order_id = order.get("id")
    if order_id in (None, ""):
        raise OrderValidationError("missing_order_id", "Shopify payload has no order id")
    p = _props(order)
    child = p.get("child_name", "")
    if not child:
        raise OrderValidationError("missing_child_name", "Personalization field 'Child's Name' is missing or empty")
    if len(child) > MAX_NAME_LEN:
        raise OrderValidationError(
            "child_name_too_long",
            f"Child's name has {len(child)} characters; layout supports up to {MAX_NAME_LEN}. Held for review.",
            stage="preflight",
        )
    if not re.fullmatch(r"[\w '\-\.]+", child, flags=re.UNICODE):
        raise OrderValidationError("child_name_unsupported_chars", "Child's name contains unsupported characters", "preflight")
    option = _norm_option(p.get("option"))
    if option is None:
        raise OrderValidationError("missing_or_unknown_option", "Personalization Option (A or B) is missing or unrecognised")
    if option == "B" and not p.get("photo"):
        raise OrderValidationError("missing_photo_upload", "Option B order has no uploaded photo reference")

    ship = order.get("shipping_address") or {}
    addr = {
        "name": ship.get("name") or " ".join(x for x in [ship.get("first_name"), ship.get("last_name")] if x),
        "street1": ship.get("address1") or "",
        "street2": ship.get("address2") or "",
        "city": ship.get("city") or "",
        "state_code": ship.get("province_code") or "",
        "country_code": ship.get("country_code") or "",
        "postcode": ship.get("zip") or "",
        "phone_number": ship.get("phone") or order.get("phone") or "",
        "email": order.get("email") or order.get("contact_email") or "",
    }
    missing = [k for k in ("name", "street1", "city", "country_code", "postcode") if not addr[k]]
    if missing:
        raise OrderValidationError("incomplete_shipping_address", "Shipping address missing: " + ", ".join(missing))
    if not addr["email"]:
        raise OrderValidationError("missing_customer_email", "Order has no customer email (Lulu shipping address requires email)")
    if not addr["street2"]:
        addr.pop("street2")
    if not addr["state_code"]:
        addr.pop("state_code")

    qty = sum(int(li.get("quantity", 1)) for li in order.get("line_items", []) or []) or 1
    ship_code = " ".join(str(s.get("code") or s.get("title") or "") for s in order.get("shipping_lines", []) or []).lower()
    level = "EXPEDITED" if "expedit" in ship_code else "EXPRESS" if "express" in ship_code else "MAIL"
    return {
        "order_id": str(order_id),
        "order_name": order.get("name") or f"#{order.get('order_number', '')}",
        "child_name": child,
        "child_age": p.get("child_age"),
        "dedication": p.get("dedication"),
        "option": option,
        "avatar": p.get("avatar"),
        "photo": p.get("photo"),
        "quantity": qty,
        "shipping_level": level,
        "shipping_address": addr,
    }


# ---------------------------------------------------------------- drawing helpers
def outline_text(c, text, x, y, size, font=FONT_BOLD, align="center", lw=None, stroke=black):
    """Hollow (stroke-only) text that a child can colour in."""
    c.saveState()
    c.setStrokeColor(stroke)
    c.setLineWidth(lw if lw is not None else max(1.2, size / 28.0))
    c.setLineJoin(1)
    t = c.beginText()
    t.setFont(font, size)
    t.setTextRenderMode(1)
    w = pdfmetrics.stringWidth(text, font, size)
    if align == "center":
        x = x - w / 2.0
    elif align == "right":
        x = x - w
    t.setTextOrigin(x, y)
    t.textOut(text)
    c.drawText(t)
    c.restoreState()


def fit_size(text, font, max_w, start, minimum=18):
    size = start
    while size > minimum and pdfmetrics.stringWidth(text, font, size) > max_w:
        size -= 2
    return size


def label(c, text, x, y, size=11, font=FONT_REG, align="center", color=black):
    c.saveState()
    c.setFillColor(color)
    c.setFont(font, size)
    {"center": c.drawCentredString, "right": c.drawRightString, "left": c.drawString}[align](x, y, text)
    c.restoreState()


def star(c, cx, cy, r, points=5, rot=90, fill=white, lw=2.2):
    p = c.beginPath()
    for i in range(points * 2):
        ang = math.radians(rot + i * 180.0 / points)
        rr = r if i % 2 == 0 else r * 0.42
        x, y = cx + rr * math.cos(ang), cy + rr * math.sin(ang)
        (p.moveTo if i == 0 else p.lineTo)(x, y)
    p.close()
    c.saveState()
    c.setFillColor(fill)
    c.setLineWidth(lw)
    c.setLineJoin(1)
    c.drawPath(p, stroke=1, fill=1)
    c.restoreState()


def circle(c, cx, cy, r, fill=white, lw=2.2):
    c.saveState()
    c.setFillColor(fill)
    c.setLineWidth(lw)
    c.circle(cx, cy, r, stroke=1, fill=1)
    c.restoreState()


def rrect(c, x, y, w, h, r=8, fill=white, lw=2.2):
    c.saveState()
    c.setFillColor(fill)
    c.setLineWidth(lw)
    c.roundRect(x, y, w, h, r, stroke=1, fill=1)
    c.restoreState()


def poly(c, pts, fill=white, lw=2.2, close=True):
    p = c.beginPath()
    p.moveTo(*pts[0])
    for q in pts[1:]:
        p.lineTo(*q)
    if close:
        p.close()
    c.saveState()
    c.setFillColor(fill)
    c.setLineWidth(lw)
    c.setLineJoin(1)
    c.drawPath(p, stroke=1, fill=int(fill is not None))
    c.restoreState()


def cloud(c, cx, cy, s=1.0, lw=2.2):
    c.saveState()
    c.setFillColor(white)
    c.setStrokeColor(white)
    c.setLineWidth(lw)
    # white fills hide overlaps, then outline bumps
    for dx, dy, r in [(-34, 0, 22), (-10, 12, 28), (18, 8, 24), (38, -2, 18)]:
        c.circle(cx + dx * s, cy + dy * s, r * s, stroke=0, fill=1)
    c.rect(cx - 36 * s, cy - 20 * s, 76 * s, 18 * s, stroke=0, fill=1)
    c.setStrokeColor(black)
    p = c.beginPath()
    p.moveTo(cx - 36 * s, cy - 20 * s)
    p.lineTo(cx + 40 * s, cy - 20 * s)
    c.drawPath(p, stroke=1, fill=0)
    for dx, dy, r, a0, ext in [(-34, 0, 22, 100, 170), (-10, 12, 28, 20, 140), (18, 8, 24, 10, 120), (38, -2, 18, -80, 130)]:
        c.arc(cx + (dx - r) * s, cy + (dy - r) * s, cx + (dx + r) * s, cy + (dy + r) * s, a0, ext)
    c.restoreState()


def heart(c, cx, cy, s=1.0, lw=2.2):
    p = c.beginPath()
    p.moveTo(cx, cy - 22 * s)
    p.curveTo(cx - 40 * s, cy + 6 * s, cx - 22 * s, cy + 36 * s, cx, cy + 12 * s)
    p.curveTo(cx + 22 * s, cy + 36 * s, cx + 40 * s, cy + 6 * s, cx, cy - 22 * s)
    c.saveState()
    c.setFillColor(white)
    c.setLineWidth(lw)
    c.drawPath(p, stroke=1, fill=1)
    c.restoreState()


def flower(c, cx, cy, r=26, petals=6, lw=2.0):
    for i in range(petals):
        a = 2 * math.pi * i / petals
        c.saveState()
        c.setFillColor(white)
        c.setLineWidth(lw)
        c.circle(cx + r * 0.75 * math.cos(a), cy + r * 0.75 * math.sin(a), r * 0.5, stroke=1, fill=1)
        c.restoreState()
    circle(c, cx, cy, r * 0.38, lw=lw)


# ---------------------------------------------------------------- avatar (Option A placeholder)
def draw_avatar(c, cx, cy, s=1.0, lw=2.4):
    """Simple child avatar drawn as line art. In production this is replaced by the
    customer's Customily avatar export (Option A) placed in the same slots."""
    c.saveState()
    c.setLineWidth(lw)
    c.setFillColor(white)
    # body / shirt
    p = c.beginPath()
    p.moveTo(cx - 46 * s, cy - 118 * s)
    p.curveTo(cx - 44 * s, cy - 70 * s, cx - 26 * s, cy - 56 * s, cx - 14 * s, cy - 52 * s)
    p.lineTo(cx + 14 * s, cy - 52 * s)
    p.curveTo(cx + 26 * s, cy - 56 * s, cx + 44 * s, cy - 70 * s, cx + 46 * s, cy - 118 * s)
    p.close()
    c.drawPath(p, stroke=1, fill=1)
    # arms
    c.setLineWidth(lw)
    p = c.beginPath()
    p.moveTo(cx + 40 * s, cy - 78 * s)
    p.curveTo(cx + 66 * s, cy - 86 * s, cx + 74 * s, cy - 110 * s, cx + 66 * s, cy - 124 * s)
    c.drawPath(p, stroke=1, fill=0)
    p = c.beginPath()
    p.moveTo(cx - 40 * s, cy - 78 * s)
    p.curveTo(cx - 62 * s, cy - 80 * s, cx - 70 * s, cy - 60 * s, cx - 64 * s, cy - 44 * s)
    c.drawPath(p, stroke=1, fill=0)
    circle(c, cx - 63 * s, cy - 38 * s, 8 * s, lw=lw)
    # neck
    c.rect(cx - 9 * s, cy - 58 * s, 18 * s, 12 * s, stroke=1, fill=1)
    # head
    circle(c, cx, cy, 46 * s, lw=lw)
    # hair
    p = c.beginPath()
    p.moveTo(cx - 46 * s, cy + 4 * s)
    p.curveTo(cx - 50 * s, cy + 56 * s, cx + 50 * s, cy + 60 * s, cx + 46 * s, cy + 2 * s)
    p.curveTo(cx + 34 * s, cy + 22 * s, cx + 20 * s, cy + 30 * s, cx + 4 * s, cy + 24 * s)
    p.curveTo(cx - 12 * s, cy + 34 * s, cx - 32 * s, cy + 26 * s, cx - 46 * s, cy + 4 * s)
    c.drawPath(p, stroke=1, fill=1)
    # ears
    circle(c, cx - 46 * s, cy - 2 * s, 7 * s, lw=lw * 0.8)
    circle(c, cx + 46 * s, cy - 2 * s, 7 * s, lw=lw * 0.8)
    # eyes, nose, smile
    c.setFillColor(black)
    c.circle(cx - 16 * s, cy - 2 * s, 3.2 * s, stroke=0, fill=1)
    c.circle(cx + 16 * s, cy - 2 * s, 3.2 * s, stroke=0, fill=1)
    c.setFillColor(white)
    p = c.beginPath()
    p.moveTo(cx - 3 * s, cy - 10 * s)
    p.curveTo(cx - 2 * s, cy - 16 * s, cx + 4 * s, cy - 16 * s, cx + 4 * s, cy - 11 * s)
    c.drawPath(p, stroke=1, fill=0)
    p = c.beginPath()
    p.moveTo(cx - 16 * s, cy - 22 * s)
    p.curveTo(cx - 8 * s, cy - 34 * s, cx + 8 * s, cy - 34 * s, cx + 16 * s, cy - 22 * s)
    c.drawPath(p, stroke=1, fill=0)
    # shirt star
    star(c, cx, cy - 88 * s, 13 * s, lw=lw * 0.8)
    c.restoreState()


# ---------------------------------------------------------------- scenes
def scene_rocket(c, name):
    cx, cy = PAGE_W / 2, 470
    # planet
    circle(c, 150, 640, 46)
    c.saveState(); c.setLineWidth(2.2)
    c.ellipse(84, 626, 216, 656, stroke=1, fill=0); c.restoreState()
    for (x, y, r) in [(470, 690, 20), (120, 470, 14), (500, 420, 16), (90, 600, 9), (520, 560, 10), (200, 720, 9)]:
        star(c, x, y, r, lw=1.8)
    # rocket fins behind body
    poly(c, [(cx - 44, cy - 60), (cx - 92, cy - 140), (cx - 40, cy - 120)])
    poly(c, [(cx + 44, cy - 60), (cx + 92, cy - 140), (cx + 40, cy - 120)])
    # flame
    poly(c, [(cx - 26, cy - 126), (cx, cy - 210), (cx + 26, cy - 126)])
    poly(c, [(cx - 12, cy - 126), (cx, cy - 176), (cx + 12, cy - 126)], lw=1.6)
    # body
    p = c.beginPath()
    p.moveTo(cx - 46, cy - 126)
    p.lineTo(cx - 46, cy + 60)
    p.curveTo(cx - 46, cy + 140, cx - 20, cy + 190, cx, cy + 214)
    p.curveTo(cx + 20, cy + 190, cx + 46, cy + 140, cx + 46, cy + 60)
    p.lineTo(cx + 46, cy - 126)
    p.close()
    c.saveState(); c.setFillColor(white); c.setLineWidth(2.6); c.drawPath(p, stroke=1, fill=1); c.restoreState()
    rrect(c, cx - 46, cy - 126, 92, 18, 3)
    circle(c, cx, cy + 80, 30, lw=2.4)
    circle(c, cx, cy + 80, 21, lw=1.6)
    # name on rocket body as colourable letters
    size = fit_size(name.upper(), FONT_BOLD, 80, 26, 12)
    c.saveState()
    c.translate(cx, cy - 10)
    c.rotate(90)
    outline_text(c, name.upper(), 0, -size / 3, size, lw=1.3)
    c.restoreState()


def scene_dino(c, name):
    # castle
    bx, by = 380, 330
    rrect(c, bx, by, 170, 190, 2)
    rrect(c, bx - 30, by, 50, 250, 2)
    rrect(c, bx + 150, by, 50, 250, 2)
    poly(c, [(bx - 36, by + 250), (bx - 5, by + 300), (bx + 26, by + 250)])
    poly(c, [(bx + 144, by + 250), (bx + 175, by + 300), (bx + 206, by + 250)])
    for i in range(5):
        c.rect(bx + 6 + i * 34, by + 190, 20, 22, stroke=1, fill=0)
    # door
    p = c.beginPath()
    p.moveTo(bx + 62, by); p.lineTo(bx + 62, by + 56)
    p.arcTo(bx + 62, by + 36, bx + 108, by + 80, 180, -180)
    p.lineTo(bx + 108, by); p.close()
    c.setLineWidth(2.2); c.drawPath(p, stroke=1, fill=0)
    for wx in (bx + 40, bx + 120):
        rrect(c, wx, by + 110, 22, 34, 10, lw=1.8)
    # banner with name on castle
    # flag
    c.line(bx + 175, by + 300, bx + 175, by + 330)
    poly(c, [(bx + 175, by + 330), (bx + 205, by + 320), (bx + 175, by + 310)])
    # friendly dinosaur
    dx, dy = 190, 330
    c.saveState(); c.setLineWidth(2.6); c.setFillColor(white)
    p = c.beginPath()
    p.moveTo(dx - 120, dy + 80)
    p.curveTo(dx - 170, dy + 70, dx - 180, dy + 20, dx - 140, dy + 10)  # tail tip
    p.curveTo(dx - 120, dy + 30, dx - 100, dy + 30, dx - 80, dy + 40)
    p.curveTo(dx - 70, dy - 10, dx + 40, dy - 20, dx + 80, dy + 20)    # belly
    p.curveTo(dx + 100, dy + 60, dx + 80, dy + 120, dx + 90, dy + 170)  # neck
    p.curveTo(dx + 92, dy + 220, dx + 150, dy + 230, dx + 176, dy + 206)  # head top/snout
    p.curveTo(dx + 190, dy + 192, dx + 180, dy + 176, dx + 160, dy + 178)
    p.curveTo(dx + 130, dy + 170, dx + 120, dy + 150, dx + 110, dy + 130)
    p.curveTo(dx + 80, dy + 110, dx + 40, dy + 120, dx - 20, dy + 116)
    p.curveTo(dx - 70, dy + 116, dx - 100, dy + 100, dx - 120, dy + 80)
    p.close()
    c.drawPath(p, stroke=1, fill=1)
    c.restoreState()
    # back plates
    for i, (px, py) in enumerate([(dx - 80, dy + 108), (dx - 40, dy + 118), (dx + 0, dy + 120), (dx + 40, dy + 116)]):
        poly(c, [(px - 14, py - 4), (px, py + 26), (px + 14, py - 4)], lw=2.0)
    # legs
    for lx in (dx - 60, dx + 20):
        rrect(c, lx, dy - 70, 40, 70, 14)
        for t in range(3):
            c.line(lx + 10 + t * 10, dy - 70, lx + 10 + t * 10, dy - 60)
    # arm
    p = c.beginPath(); p.moveTo(dx + 70, dy + 70); p.curveTo(dx + 100, dy + 64, dx + 104, dy + 44, dx + 92, dy + 40)
    c.setLineWidth(2.2); c.drawPath(p, stroke=1, fill=0)
    # eye & smile
    c.setFillColor(black); c.circle(dx + 132, dy + 200, 4, stroke=0, fill=1); c.setFillColor(white)
    p = c.beginPath(); p.moveTo(dx + 150, dy + 188); p.curveTo(dx + 160, dy + 182, dx + 170, dy + 186, dx + 174, dy + 192)
    c.drawPath(p, stroke=1, fill=0)
    # spots
    for (sx, sy, r) in [(dx - 50, dy + 50, 10), (dx - 10, dy + 36, 12), (dx + 30, dy + 56, 9), (dx - 90, dy + 60, 7)]:
        circle(c, sx, sy, r, lw=1.6)
    # ground
    c.setLineWidth(2.0); c.line(60, dy - 72, PAGE_W - 60, dy - 72)
    flower(c, 90, dy - 50, 16, lw=1.6)
    # name banner held above the dino? put on castle wall


def scene_mandala(c, name):
    cx, cy = PAGE_W / 2, 450
    c.saveState(); c.setLineWidth(2.0)
    for r in (250, 232, 150, 132, 70):
        c.circle(cx, cy, r, stroke=1, fill=0)
    c.restoreState()
    # outer petals
    for i in range(16):
        a = 2 * math.pi * i / 16
        c.saveState()
        c.translate(cx, cy); c.rotate(math.degrees(a))
        p = c.beginPath(); p.moveTo(150, 0)
        p.curveTo(180, 40, 215, 30, 232, 0)
        p.curveTo(215, -30, 180, -40, 150, 0)
        c.setFillColor(white); c.setLineWidth(1.8); c.drawPath(p, stroke=1, fill=0)
        c.restoreState()
    for i in range(24):
        a = 2 * math.pi * i / 24
        circle(c, cx + 241 * math.cos(a), cy + 241 * math.sin(a), 6, lw=1.4)
    for i in range(12):
        a = 2 * math.pi * i / 12 + math.pi / 12
        c.saveState(); c.translate(cx, cy); c.rotate(math.degrees(a))
        p = c.beginPath(); p.moveTo(70, 0)
        p.curveTo(90, 26, 120, 22, 132, 0)
        p.curveTo(120, -22, 90, -26, 70, 0)
        c.setLineWidth(1.8); c.drawPath(p, stroke=1, fill=0)
        star(c, 190, 0, 12, lw=1.3)
        c.restoreState()
    for i in range(8):
        a = 2 * math.pi * i / 8
        c.saveState(); c.translate(cx, cy); c.rotate(math.degrees(a))
        p = c.beginPath(); p.moveTo(18, 0)
        p.curveTo(30, 18, 55, 16, 70, 0)
        p.curveTo(55, -16, 30, -18, 18, 0)
        c.setLineWidth(1.8); c.drawPath(p, stroke=1, fill=0)
        c.restoreState()
    circle(c, cx, cy, 18, lw=1.8)


def scene_balloons(c, name):
    base_y = 250
    positions = [(-150, 420, 0), (-75, 480, 0), (0, 510, 0), (75, 480, 0), (150, 420, 0)]
    cx = PAGE_W / 2
    for dx, y, _ in positions:
        x = cx + dx
        c.saveState(); c.setLineWidth(2.2); c.setFillColor(white)
        c.ellipse(x - 44, y - 56, x + 44, y + 56, stroke=1, fill=1)
        poly(c, [(x - 7, y - 56), (x + 7, y - 56), (x, y - 66)], lw=1.6)
        p = c.beginPath(); p.moveTo(x, y - 66)
        p.curveTo(x + 20, y - 120, x - 30, y - 160, cx, base_y)
        c.drawPath(p, stroke=1, fill=0)
        # stripes
        c.setLineWidth(1.4)
        c.arc(x - 26, y - 56, x + 26, y + 56, 200, 140)
        c.restoreState()
    # basket
    poly(c, [(cx - 50, base_y), (cx + 50, base_y), (cx + 38, base_y - 60), (cx - 38, base_y - 60)])
    for i in range(1, 5):
        c.line(cx - 50 + i * 20, base_y, cx - 38 + i * 15.2, base_y - 60)
    c.line(cx - 44, base_y - 30, cx + 44, base_y - 30)
    cloud(c, 120, 640, 0.9)
    cloud(c, 510, 680, 0.8)
    star(c, 110, 330, 14, lw=1.6)
    star(c, 520, 340, 14, lw=1.6)


def scene_underwater(c, name):
    # big fish
    fx, fy = 280, 470
    c.saveState(); c.setFillColor(white); c.setLineWidth(2.4)
    c.ellipse(fx - 130, fy - 80, fx + 110, fy + 80, stroke=1, fill=1)
    poly(c, [(fx + 100, fy), (fx + 170, fy + 60), (fx + 170, fy - 60)])
    p = c.beginPath(); p.moveTo(fx - 20, fy + 76); p.curveTo(fx + 10, fy + 120, fx + 50, fy + 110, fx + 40, fy + 70)
    c.drawPath(p, stroke=1, fill=1)
    c.restoreState()
    circle(c, fx - 80, fy + 22, 12, lw=2)
    c.setFillColor(black); c.circle(fx - 78, fy + 22, 5, stroke=0, fill=1); c.setFillColor(white)
    c.setLineWidth(1.8); c.arc(fx - 110, fy - 40, fx - 50, fy + 10, 250, 60)
    for i in range(3):
        c.saveState(); c.setLineWidth(1.8)
        c.arc(fx - 40 + i * 36, fy - 50, fx + 10 + i * 36, fy + 50, 100, 160)
        c.restoreState()
    # small fish
    for (sx, sy, s) in [(470, 640, 0.45), (130, 300, 0.4)]:
        c.saveState(); c.setFillColor(white); c.setLineWidth(2)
        c.ellipse(sx - 60 * s * 2, sy - 30 * s * 2, sx + 50 * s * 2, sy + 30 * s * 2, stroke=1, fill=1)
        poly(c, [(sx + 46 * s * 2, sy), (sx + 80 * s * 2, sy + 26 * s * 2), (sx + 80 * s * 2, sy - 26 * s * 2)], lw=2)
        c.setFillColor(black); c.circle(sx - 36 * s * 2, sy + 6 * s * 2, 3, stroke=0, fill=1)
        c.restoreState()
    # bubbles
    for (bx, by, r) in [(470, 560, 12), (490, 520, 8), (450, 520, 6), (150, 640, 14), (180, 680, 9), (130, 690, 6)]:
        circle(c, bx, by, r, lw=1.6)
    # seaweed
    for sx in (80, 540, 500):
        p = c.beginPath(); p.moveTo(sx, 215)
        p.curveTo(sx - 24, 260, sx + 24, 300, sx - 10, 350)
        c.setLineWidth(2.2); c.drawPath(p, stroke=1, fill=0)
    c.setLineWidth(2.0)
    p = c.beginPath(); p.moveTo(50, 215)
    for i in range(6):
        p.curveTo(50 + i * 90 + 30, 230, 50 + i * 90 + 60, 200, 50 + (i + 1) * 90, 215)
    c.drawPath(p, stroke=1, fill=0)


def scene_shapes(c, name):
    top = 700
    left = 80
    cell_w, cell_h = (PAGE_W - 160) / 3, 150
    shapes = ["circle", "square", "triangle", "star", "heart", "hexagon", "oval", "diamond", "rectangle"]
    for i, sh in enumerate(shapes):
        col, row = i % 3, i // 3
        x0 = left + col * cell_w
        y0 = top - (row + 1) * cell_h
        cx, cy = x0 + cell_w / 2, y0 + cell_h / 2 + 12
        rrect(c, x0 + 6, y0 + 4, cell_w - 12, cell_h - 8, 10, lw=1.2)
        r = 42
        if sh == "circle":
            circle(c, cx, cy, r)
        elif sh == "square":
            c.setLineWidth(2.2); c.rect(cx - r, cy - r, 2 * r, 2 * r, stroke=1, fill=0)
        elif sh == "triangle":
            poly(c, [(cx - r, cy - r * 0.8), (cx + r, cy - r * 0.8), (cx, cy + r)])
        elif sh == "star":
            star(c, cx, cy, r + 4)
        elif sh == "heart":
            heart(c, cx, cy - 4, 1.25)
        elif sh == "hexagon":
            poly(c, [(cx + r * math.cos(math.radians(60 * k)), cy + r * math.sin(math.radians(60 * k))) for k in range(6)])
        elif sh == "oval":
            c.setLineWidth(2.2); c.ellipse(cx - r * 1.25, cy - r * 0.75, cx + r * 1.25, cy + r * 0.75, stroke=1, fill=0)
        elif sh == "diamond":
            poly(c, [(cx, cy + r), (cx + r * 0.75, cy), (cx, cy - r), (cx - r * 0.75, cy)])
        elif sh == "rectangle":
            c.setLineWidth(2.2); c.rect(cx - r * 1.3, cy - r * 0.65, r * 2.6, r * 1.3, stroke=1, fill=0)
        label(c, sh.upper(), cx, y0 + 12, 10)


SCENES = [
    ("Blast Off, {name}!", scene_rocket, "Colour the rocket and the stars."),
    ("{name} and the Friendly Dinosaur", scene_dino, "Colour the dinosaur and the castle."),
    ("{name}'s Magic Mandala", scene_mandala, "Colour every ring a different colour."),
    ("Up, Up and Away, {name}!", scene_balloons, "Give each balloon its own pattern."),
    ("{name} Explores the Ocean", scene_underwater, "Colour the fish and count the bubbles."),
    ("Shape Hunt with {name}", scene_shapes, "Colour each shape and say its name."),
]


# ---------------------------------------------------------------- page furniture
def trim_marks_note(c):
    """Invisible-to-print metadata is not drawn; nothing is drawn in bleed except art."""
    return


def page_frame(c):
    # thin decorative border inside the safe area
    c.saveState()
    c.setLineWidth(1.4)
    m = BLEED + 0.3 * PT
    c.roundRect(m, m, PAGE_W - 2 * m, PAGE_H - 2 * m, 14, stroke=1, fill=0)
    c.restoreState()


def name_banner(c, name, y=118):
    w = min(PAGE_W - 2 * (BLEED + SAFE), 420)
    x = (PAGE_W - w) / 2
    rrect(c, x, y, w, 74, 18, lw=2.2)
    # ribbon tails
    poly(c, [(x, y + 56), (x - 26, y + 66), (x - 16, y + 37), (x - 26, y + 8), (x, y + 18)], lw=1.8)
    poly(c, [(x + w, y + 56), (x + w + 26, y + 66), (x + w + 16, y + 37), (x + w + 26, y + 8), (x + w, y + 18)], lw=1.8)
    size = fit_size(name, FONT_BOLD, w - 40, 48, 20)
    outline_text(c, name, PAGE_W / 2, y + 37 - size * 0.35, size)


def set_boxes(c):
    c.setBleedBox((0, 0, c._pagesize[0], c._pagesize[1]))
    c.setTrimBox((BLEED, BLEED, c._pagesize[0] - BLEED, c._pagesize[1] - BLEED))


def possessive(name: str) -> str:
    return f"{name}'" if name.lower().endswith("s") else f"{name}'s"


def render_interior(path: Path, info: dict) -> int:
    name = info["child_name"]
    c = canvas.Canvas(str(path), pagesize=(PAGE_W, PAGE_H))
    c.setFont(FONT_REG, 10)
    c.setTitle(f"{possessive(name)} Coloring Book")
    c.setAuthor("Personalized coloring book pipeline (demo)")
    cx = PAGE_W / 2

    # page 1: title / dedication (colourable)
    set_boxes(c)
    page_frame(c)
    star(c, 110, 700, 22); star(c, PAGE_W - 110, 700, 22)
    star(c, 150, 640, 12, lw=1.6); star(c, PAGE_W - 150, 640, 12, lw=1.6)
    label(c, "This Coloring Book", cx, 700, 34, FONT_BOLD)
    label(c, "Belongs to", cx, 652, 34, FONT_BOLD)
    size = fit_size(name + "!", FONT_BOLD, PAGE_W - 2 * (BLEED + SAFE) - 20, 92, 36)
    outline_text(c, name + "!", cx, 540, size, lw=3.0)
    label(c, "(colour in the letters of your name)", cx, 512, 11)
    draw_avatar(c, cx, 380, 1.0)
    if info.get("dedication"):
        ded = info["dedication"]
        lines = []
        words, cur = ded.split(), ""
        for w in words:
            if pdfmetrics.stringWidth((cur + " " + w).strip(), FONT_REG, 14) > PAGE_W - 2 * (BLEED + SAFE) - 40:
                lines.append(cur); cur = w
            else:
                cur = (cur + " " + w).strip()
        lines.append(cur)
        y = 200
        for ln in lines[:3]:
            label(c, ln, cx, y, 14)
            y -= 20
    if info.get("child_age"):
        label(c, f"Age {info['child_age']}", cx, 130, 16, FONT_BOLD)
    label(c, "A personalized coloring adventure", cx, 80, 12)
    c.showPage()

    # pages 2..31: scenes (colouring page on odd pages? keep every page a colouring page)
    content_pages = INTERIOR_PAGES - 2
    for i in range(content_pages):
        title_t, fn, hint = SCENES[i % len(SCENES)]
        set_boxes(c)
        page_frame(c)
        title = title_t.format(name=name)
        tsize = fit_size(title, FONT_BOLD, PAGE_W - 2 * (BLEED + SAFE) - 10, 28, 16)
        outline_text(c, title, cx, PAGE_H - BLEED - SAFE - 24, tsize, lw=1.4)
        fn(c, name)
        name_banner(c, name, y=128)
        label(c, hint, cx, 96, 11)
        label(c, str(i + 2), PAGE_W - BLEED - SAFE, 58, 10)
        c.showPage()

    # last page: certificate
    set_boxes(c)
    page_frame(c)
    label(c, "Great Job,", cx, 680, 36, FONT_BOLD)
    size = fit_size(name + "!", FONT_BOLD, PAGE_W - 2 * (BLEED + SAFE) - 20, 80, 32)
    outline_text(c, name + "!", cx, 580, size, lw=2.8)
    label(c, "You coloured this whole book!", cx, 530, 18)
    for k, (x, y, r) in enumerate([(cx - 150, 400, 50), (cx, 420, 66), (cx + 150, 400, 50)]):
        star(c, x, y, r, lw=2.4)
    draw_avatar(c, cx, 250, 0.75)
    label(c, "The End", cx, 90, 16, FONT_BOLD)
    c.showPage()
    c.save()
    return INTERIOR_PAGES


def render_cover(path: Path, info: dict, page_count: int) -> dict:
    name = info["child_name"]
    spine = spine_width_in(page_count) * PT
    cover_w = 2 * BLEED + 2 * TRIM_W + spine
    cover_h = TRIM_H + 2 * BLEED
    c = canvas.Canvas(str(path), pagesize=(cover_w, cover_h))
    c.setFont(FONT_REG, 10)
    c.setTitle(f"{possessive(name)} Coloring Book - cover")
    back_x0 = BLEED
    spine_x0 = BLEED + TRIM_W
    front_x0 = spine_x0 + spine
    # background tints (light grey prints fine on B&W/colour covers; kept light)
    c.setFillColor(PALE)
    c.rect(0, 0, cover_w, cover_h, stroke=0, fill=1)
    c.setStrokeColor(black)
    c.setFillColor(black)

    # ---- back cover
    bcx = back_x0 + TRIM_W / 2
    c.setFillColor(white)
    c.roundRect(back_x0 + 0.5 * PT, BLEED + 0.5 * PT, TRIM_W - PT, TRIM_H - PT, 16, stroke=1, fill=1)
    c.setFillColor(black)
    label(c, "A coloring adventure", bcx, cover_h - BLEED - 1.3 * PT, 26, FONT_BOLD)
    label(c, "made just for", bcx, cover_h - BLEED - 1.8 * PT, 26, FONT_BOLD)
    outline_text(c, name, bcx, cover_h - BLEED - 2.8 * PT, fit_size(name, FONT_BOLD, TRIM_W - 2 * PT, 54, 28), lw=2.2)
    blurb = [
        f"Join {name} on a journey through rockets, friendly",
        "dinosaurs, magic mandalas, hot-air balloons and the ocean.",
        f"Every page stars {name}, with {possessive(name)} name to colour in.",
    ]
    y = cover_h / 2 + 40
    for ln in blurb:
        label(c, ln, bcx, y, 13)
        y -= 20
    for (x, yy, r) in [(bcx - 170, y - 60, 26), (bcx - 90, y - 90, 18), (bcx + 100, y - 70, 24), (bcx + 170, y - 110, 16)]:
        star(c, x, yy, r, lw=1.8)
    flower(c, bcx, y - 80, 30)
    # barcode area must stay clear (lower right of back cover)
    c.saveState()
    c.setFillColor(white)
    c.setStrokeColor(LIGHT)
    c.setLineWidth(0.6)
    c.roundRect(back_x0 + TRIM_W - 2.55 * PT, BLEED + 0.6 * PT, 1.85 * PT, 1.05 * PT, 4, stroke=1, fill=1)
    c.restoreState()
    c.setFillColor(black)

    # ---- spine (narrow at 32 pages: no text; Lulu advises spine text only on thicker books)
    c.setFillColor(LIGHT)
    c.rect(spine_x0, 0, spine, cover_h, stroke=0, fill=1)
    c.setFillColor(black)

    # ---- front cover
    fcx = front_x0 + TRIM_W / 2
    c.setFillColor(white)
    c.roundRect(front_x0 + 0.5 * PT, BLEED + 0.5 * PT, TRIM_W - PT, TRIM_H - PT, 16, stroke=1, fill=1)
    c.setFillColor(black)
    label(c, possessive(name).upper(), fcx, cover_h - BLEED - 1.25 * PT, fit_size(possessive(name).upper(), FONT_BOLD, TRIM_W - 2 * PT, 40, 22), FONT_BOLD)
    outline_text(c, "COLORING", fcx, cover_h - BLEED - 2.35 * PT, 66, lw=2.6)
    outline_text(c, "BOOK", fcx, cover_h - BLEED - 3.35 * PT, 66, lw=2.6)
    for (x, yy, r) in [(front_x0 + 0.95 * PT, cover_h - BLEED - 1.2 * PT, 18), (front_x0 + TRIM_W - 0.95 * PT, cover_h - BLEED - 1.2 * PT, 18),
                       (front_x0 + 1.1 * PT, cover_h - BLEED - 3.3 * PT, 12), (front_x0 + TRIM_W - 1.1 * PT, cover_h - BLEED - 3.3 * PT, 12)]:
        star(c, x, yy, r, lw=1.8)
    draw_avatar(c, fcx, cover_h / 2 - 60, 1.35, lw=2.8)
    # crayon cups / decorations
    flower(c, front_x0 + 1.2 * PT, BLEED + 1.5 * PT, 26)
    flower(c, front_x0 + TRIM_W - 1.2 * PT, BLEED + 1.5 * PT, 26)
    rrect(c, fcx - 150, BLEED + 0.75 * PT, 300, 40, 12, lw=2)
    label(c, "Personalized Coloring Storybook", fcx, BLEED + 0.75 * PT + 13, 15, FONT_BOLD)
    c.showPage()
    c.save()
    return {"cover_width_in": round(cover_w / PT, 4), "cover_height_in": round(cover_h / PT, 4),
            "spine_width_in": round(spine / PT, 4)}


# ---------------------------------------------------------------- preflight
def pdf_pages_and_sizes(path: Path):
    out = subprocess.run(["pdfinfo", "-f", "1", "-l", "999", "-box", str(path)], capture_output=True, text=True)
    if out.returncode != 0:
        raise OrderValidationError("pdf_unreadable", f"pdfinfo failed for {path.name}: {out.stderr.strip()}", "preflight")
    pages = int(re.search(r"^Pages:\s+(\d+)", out.stdout, re.M).group(1))
    sizes = [(float(a), float(b)) for a, b in re.findall(r"^Page\s+\d+ size:\s+([\d\.]+) x ([\d\.]+)", out.stdout, re.M)]
    return pages, sizes, out.stdout


def preflight(interior: Path, cover: Path, cover_dims: dict) -> dict:
    report = {}
    for p in (interior, cover):
        if not p.exists() or p.stat().st_size == 0:
            raise OrderValidationError("pdf_missing", f"{p.name} was not generated", "preflight")
    n, sizes, _ = pdf_pages_and_sizes(interior)
    if n != INTERIOR_PAGES:
        raise OrderValidationError("interior_page_count", f"Interior has {n} pages, expected {INTERIOR_PAGES}", "preflight")
    if n % 2:
        raise OrderValidationError("interior_page_count_odd", "Interior page count must be even", "preflight")
    for w, h in sizes:
        if abs(w - PAGE_W) > 1 or abs(h - PAGE_H) > 1:
            raise OrderValidationError("interior_size", f"Interior page size {w}x{h} pt, expected {PAGE_W}x{PAGE_H}", "preflight")
    cn, csizes, _ = pdf_pages_and_sizes(cover)
    if cn != 1:
        raise OrderValidationError("cover_pages", f"Cover must be a single spread page, found {cn}", "preflight")
    ew, eh = cover_dims["cover_width_in"] * PT, cover_dims["cover_height_in"] * PT
    if abs(csizes[0][0] - ew) > 1 or abs(csizes[0][1] - eh) > 1:
        raise OrderValidationError("cover_size", f"Cover size {csizes[0]} pt, expected ({ew:.2f}, {eh:.2f})", "preflight")
    report.update(interior_pages=n, interior_page_size_in=[round(PAGE_W / PT, 3), round(PAGE_H / PT, 3)],
                  cover_pages=cn, cover_size_in=[cover_dims["cover_width_in"], cover_dims["cover_height_in"]],
                  bleed_in=0.125, result="pass")
    return report


def md5_of(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------- Lulu
def build_lulu_payload(info: dict, interior: Path, cover: Path, file_base_url: str, contact_email: str) -> dict:
    oid = info["order_id"]
    base = file_base_url.rstrip("/")
    return {
        "external_id": oid,
        "contact_email": contact_email,
        "shipping_level": info["shipping_level"],
        "line_items": [
            {
                "external_id": f"{oid}-1",
                "title": f"{possessive(info['child_name'])} Coloring Book",
                "quantity": info["quantity"],
                "pod_package_id": POD_PACKAGE_ID,
                "interior": {"source_url": f"{base}/{oid}/interior.pdf", "source_md5sum": md5_of(interior)},
                "cover": {"source_url": f"{base}/{oid}/cover.pdf", "source_md5sum": md5_of(cover)},
            }
        ],
        "shipping_address": info["shipping_address"],
    }


def validate_lulu_payload(p: dict) -> list[str]:
    errs = []
    for k in ("contact_email", "shipping_level", "line_items", "shipping_address", "external_id"):
        if not p.get(k):
            errs.append(f"missing {k}")
    if p.get("shipping_level") not in {"MAIL", "PRIORITY_MAIL", "GROUND_HD", "GROUND_BUS", "GROUND", "EXPEDITED", "EXPRESS"}:
        errs.append("invalid shipping_level")
    for li in p.get("line_items", []):
        for k in ("quantity", "pod_package_id", "interior", "cover"):
            if not li.get(k):
                errs.append(f"line_item missing {k}")
        if not re.fullmatch(r"[A-Z0-9]{9}\.[A-Z]{2}\.[A-Z]{3}\.[A-Z]{2}\.[A-Z0-9]{8}\.[A-Z]{3}", li.get("pod_package_id", "")):
            errs.append("pod_package_id is not in Lulu dotted format")
        for part in ("interior", "cover"):
            if not str(li.get(part, {}).get("source_url", "")).startswith("https://"):
                errs.append(f"{part}.source_url must be a public https URL")
    for k in ("name", "street1", "city", "country_code", "postcode", "phone_number", "email"):
        if k not in p.get("shipping_address", {}):
            errs.append(f"shipping_address missing {k}")
    return errs


def _http_json(url, data=None, headers=None, method="POST", timeout=30):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:500]
        raise LuluAPIError(f"Lulu HTTP {e.code}: {body}", e.code)
    except urllib.error.URLError as e:
        raise LuluAPIError(f"Lulu connection error: {e.reason}")


def lulu_token(env: str) -> str:
    key, secret = os.environ.get("LULU_CLIENT_KEY"), os.environ.get("LULU_CLIENT_SECRET")
    if not key or not secret:
        raise LuluAPIError("LULU_CLIENT_KEY / LULU_CLIENT_SECRET not set for sandbox submission")
    auth = base64.b64encode(f"{key}:{secret}".encode()).decode()
    _, tok = _http_json(
        f"{LULU_BASE[env]}/auth/realms/glasstree/protocol/openid-connect/token",
        data=urllib.parse.urlencode({"grant_type": "client_credentials"}).encode(),
        headers={"Authorization": f"Basic {auth}", "Content-Type": "application/x-www-form-urlencoded"},
    )
    return tok["access_token"]


def submit_to_lulu(payload: dict, mode: str, simulate_failure: bool = False) -> dict:
    """mode: dry-run (no network) | sandbox (real POST to api.sandbox.lulu.com)."""
    if simulate_failure:
        raise LuluAPIError("Simulated Lulu API failure: HTTP 503 Service Unavailable", 503)
    if mode == "dry-run":
        return {"id": None, "status": {"name": "DRY_RUN_NOT_SUBMITTED"},
                "endpoint": f"{LULU_BASE['sandbox']}/print-jobs/", "dry_run": True}
    if mode != "sandbox":
        raise LuluAPIError("Only dry-run and sandbox modes are enabled in this proof of concept")
    token = lulu_token("sandbox")
    status, body = _http_json(
        f"{LULU_BASE['sandbox']}/print-jobs/",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    return body


# ---------------------------------------------------------------- alerts
def write_alert(alerts_dir: Path, order_id, webhook_id, stage, code, message, severity="error", extra=None) -> Path:
    alerts_dir.mkdir(parents=True, exist_ok=True)
    alert = {
        "alert_type": "coloring_book_pipeline_error",
        "severity": severity,
        "timestamp": now_iso(),
        "shopify_order_id": order_id,
        "shopify_webhook_id": webhook_id,
        "stage": stage,
        "error_code": code,
        "message": message,
        "action_required": "Order parked; no print job was created. Review and re-run after fixing.",
        "notify": ["shop_owner_email"],
    }
    if extra:
        alert.update(extra)
    safe = re.sub(r"[^\w\-]", "_", str(order_id or "unknown"))
    path = alerts_dir / f"alert_{safe}_{dt.datetime.now().strftime('%Y%m%dT%H%M%S%f')}.json"
    path.write_text(json.dumps(alert, indent=2))
    with open(alerts_dir / "alerts.jsonl", "a") as f:
        f.write(json.dumps(alert) + "\n")
    return path


# ---------------------------------------------------------------- Lulu status -> Shopify fulfillment (stub)
def verify_lulu_webhook(raw_body: bytes, header_hmac: str, api_secret: str) -> bool:
    """Lulu signs webhook submissions with HMAC-SHA256 of the raw body using the API secret (Lulu-HMAC-SHA256)."""
    digest = hmac.new(api_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(digest, (header_hmac or "").lower())


def handle_lulu_status(ledger: Ledger, event: dict, alerts_dir: Path) -> dict:
    """Stub: maps a Lulu PRINT_JOB_STATUS_CHANGED payload to a Shopify fulfillment request.
    Does not call Shopify; returns the payload that would be sent to
    POST /admin/api/2024-10/fulfillments.json (with notify_customer=true)."""
    data = event.get("data", event)
    order_id = str(data.get("external_id") or "")
    status = (data.get("status") or {}).get("name")
    row = ledger.get(order_id) if order_id else None
    if row is None:
        p = write_alert(alerts_dir, order_id, None, "tracking", "unknown_lulu_external_id",
                        "Lulu status update does not match any Shopify order", severity="warning")
        return {"result": "unknown_order", "alert": str(p)}
    if status in ("REJECTED", "ERROR"):
        ledger.update(order_id, last_error=f"Lulu status {status}")
        p = write_alert(alerts_dir, order_id, None, "lulu_status", f"lulu_{status.lower()}",
                        json.dumps((data.get("status") or {}).get("message") or data.get("line_item_statuses") or {})[:500])
        ledger.audit(order_id, None, "lulu_status_" + status.lower())
        return {"result": "alert", "alert": str(p)}
    if status != "SHIPPED":
        ledger.audit(order_id, None, "lulu_status_" + str(status).lower())
        return {"result": "noted", "status": status}
    tracking_ids, tracking_urls = [], []
    for li in data.get("line_items", []) or []:
        t = li.get("tracking_id")
        if t:
            tracking_ids += [x.strip() for x in str(t).split(",") if x.strip()]
        tracking_urls += li.get("tracking_urls") or []
    fulfillment = {
        "fulfillment": {
            "notify_customer": True,
            "tracking_info": {"number": tracking_ids[0] if tracking_ids else None,
                              "url": tracking_urls[0] if tracking_urls else None, "company": "Lulu"},
            "_shopify_order_id": order_id,
            "_note": "Stub only: resolve fulfillment_order_id via GET /orders/{id}/fulfillment_orders.json before posting.",
        }
    }
    ledger.update(order_id, status="shipped", tracking_number=tracking_ids[0] if tracking_ids else None,
                  tracking_url=tracking_urls[0] if tracking_urls else None,
                  shopify_fulfillment=json.dumps(fulfillment))
    ledger.audit(order_id, None, "shipped_tracking_written_back", fulfillment)
    return {"result": "shipped", "shopify_fulfillment_request": fulfillment}


# ---------------------------------------------------------------- main pipeline
def process_webhook(raw_body: bytes, webhook_id: str, out_dir: Path, mode: str = "dry-run",
                    simulate_lulu_failure: bool = False, shopify_hmac: str | None = None,
                    file_base_url: str = "https://files.example.test/orders",
                    contact_email: str = "owner@example-shop.test") -> dict:
    out_dir = Path(out_dir)
    alerts_dir = out_dir / "alerts"
    ledger = Ledger(out_dir / "ledger.sqlite")
    order_id = None
    try:
        secret = os.environ.get("SHOPIFY_WEBHOOK_SECRET")
        if secret and shopify_hmac is not None and not verify_shopify_hmac(raw_body, shopify_hmac, secret):
            p = write_alert(alerts_dir, None, webhook_id, "webhook_auth", "invalid_shopify_hmac", "Shopify HMAC verification failed")
            return {"result": "rejected", "reason": "invalid_shopify_hmac", "alert": str(p)}
        try:
            order = json.loads(raw_body.decode("utf-8"))
        except Exception as e:
            p = write_alert(alerts_dir, None, webhook_id, "parse", "invalid_json", f"Webhook body is not valid JSON: {e}")
            return {"result": "failed", "reason": "invalid_json", "alert": str(p)}
        order_id = str(order.get("id")) if order.get("id") not in (None, "") else None
        if not webhook_id:
            webhook_id = "no-webhook-id-" + (order_id or "unknown")
        if order_id is None:
            p = write_alert(alerts_dir, None, webhook_id, "validation", "missing_order_id", "Shopify payload has no order id")
            return {"result": "failed", "reason": "missing_order_id", "alert": str(p)}

        claimed, reason, prev = ledger.claim(order_id, webhook_id, order.get("name"))
        if not claimed:
            ledger.audit(order_id, webhook_id, "duplicate_skipped", {"reason": reason, "existing_status": prev})
            return {"result": "skipped_duplicate", "order_id": order_id, "webhook_id": webhook_id,
                    "reason": reason, "existing_status": prev,
                    "lulu_jobs_created_for_order": ledger.count_audit(order_id, "lulu_submitted")
                    + ledger.count_audit(order_id, "lulu_dry_run_prepared")}
        ledger.audit(order_id, webhook_id, "claimed", {"reason": reason})

        try:
            info = extract_order(order)
            ledger.update(order_id, option=info["option"], child_name=info["child_name"])
            odir = out_dir / "orders" / order_id
            odir.mkdir(parents=True, exist_ok=True)
            interior, cover = odir / "interior.pdf", odir / "cover.pdf"
            pages = render_interior(interior, info)
            cover_dims = render_cover(cover, info, pages)
            ledger.audit(order_id, webhook_id, "pdfs_generated", {"interior": str(interior), "cover": str(cover)})
            report = preflight(interior, cover, cover_dims)
            ledger.audit(order_id, webhook_id, "preflight_passed", report)
            payload = build_lulu_payload(info, interior, cover, file_base_url, contact_email)
            errs = validate_lulu_payload(payload)
            if errs:
                raise OrderValidationError("lulu_payload_invalid", "; ".join(errs), "lulu_payload")
            payload_path = odir / "lulu_print_job_request.json"
            payload_path.write_text(json.dumps(payload, indent=2))
            request_meta = {"method": "POST", "url": f"{LULU_BASE['sandbox']}/print-jobs/", "mode": mode,
                            "authorization": "Bearer <OAuth2 client-credentials token>"}
            (odir / "lulu_request_meta.json").write_text(json.dumps(request_meta, indent=2))
            try:
                resp = submit_to_lulu(payload, mode, simulate_lulu_failure)
            except LuluAPIError as e:
                # Submission failed: Lulu did not accept a job, so a retry is safe.
                raise OrderValidationError("lulu_submission_failed", str(e), "lulu_submit") from e
            job_id = resp.get("id")
            ledger.update(order_id, status="submitted", lulu_job_id=str(job_id) if job_id else f"dryrun-{order_id}",
                          lulu_mode=mode, interior_path=str(interior), cover_path=str(cover),
                          payload_path=str(payload_path), last_error=None)
            ledger.webhook_outcome(webhook_id, "submitted")
            ledger.audit(order_id, webhook_id, "lulu_dry_run_prepared" if mode == "dry-run" else "lulu_submitted",
                         {"mode": mode, "response": resp})
            audit = {
                "order_id": order_id, "order_name": info["order_name"], "webhook_id": webhook_id,
                "option": info["option"], "child_name": info["child_name"], "status": "submitted",
                "lulu_mode": mode, "lulu_job_id": str(job_id) if job_id else f"dryrun-{order_id}",
                "interior_pdf": str(interior), "cover_pdf": str(cover), "preflight": report,
                "cover_dimensions": cover_dims, "lulu_request": request_meta, "processed_at": now_iso(),
            }
            (odir / "audit.json").write_text(json.dumps(audit, indent=2))
            return {"result": "submitted" if mode != "dry-run" else "dry_run_prepared", **audit}
        except OrderValidationError as e:
            new_status = "held" if e.stage == "preflight" else "failed"
            ledger.update(order_id, status=new_status, last_error=f"{e.code}: {e}")
            ledger.webhook_outcome(webhook_id, new_status)
            ledger.audit(order_id, webhook_id, new_status, {"code": e.code, "message": str(e)})
            p = write_alert(alerts_dir, order_id, webhook_id, e.stage, e.code, str(e))
            return {"result": new_status, "order_id": order_id, "reason": e.code, "message": str(e), "alert": str(p)}
    except Exception as e:  # never crash the webhook handler
        if order_id:
            try:
                ledger.update(order_id, status="failed", last_error=f"unexpected: {e}")
            except Exception:
                pass
        p = write_alert(alerts_dir, order_id, webhook_id, "unexpected", type(e).__name__, str(e))
        return {"result": "failed", "order_id": order_id, "reason": "unexpected_error", "message": str(e), "alert": str(p)}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("payload", help="Shopify orders/paid webhook JSON file")
    ap.add_argument("--webhook-id", default=None, help="X-Shopify-Webhook-Id header value")
    ap.add_argument("--hmac", default=None, help="X-Shopify-Hmac-Sha256 header value (checked if SHOPIFY_WEBHOOK_SECRET is set)")
    ap.add_argument("--out", default=str(HERE / "output"))
    ap.add_argument("--mode", choices=["dry-run", "sandbox"], default="dry-run")
    ap.add_argument("--simulate-lulu-failure", action="store_true")
    ap.add_argument("--file-base-url", default="https://files.example.test/orders")
    ap.add_argument("--contact-email", default="owner@example-shop.test")
    ap.add_argument("--lulu-status", default=None, help=" instead process a Lulu PRINT_JOB_STATUS_CHANGED JSON file (tracking stub)")
    a = ap.parse_args()
    out = Path(a.out)
    if a.lulu_status:
        ledger = Ledger(out / "ledger.sqlite")
        res = handle_lulu_status(ledger, json.loads(Path(a.lulu_status).read_text()), out / "alerts")
    else:
        raw = Path(a.payload).read_bytes()
        wid = a.webhook_id
        if wid is None:
            try:
                wid = "auto-" + str(json.loads(raw).get("id"))
            except Exception:
                wid = "auto-unknown"
        res = process_webhook(raw, wid, out, a.mode, a.simulate_lulu_failure, a.hmac, a.file_base_url, a.contact_email)
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
