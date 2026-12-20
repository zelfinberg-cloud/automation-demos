"""
Phase 1 Audit Microservice & Speed-to-Lead Router PoC
Zero external dependencies (Python 3.11+ stdlib) for deterministic local verification.
Implements:
  - Mandatory SSRF hardening (scheme + DNS + private/reserved IPv4/IPv6 CIDR blocking)
  - Sliding-window IP rate limiting (3 scans/IP/hour -> HTTP 429)
  - Priority queue (high preempts low) + host free-RAM guardrail (< 1.5 GB pauses batch)
  - Daily API spend circuit breakers (DataForSEO, Gemini, Twilio)
  - Legacy legal vendor, accessibility overlay, and pre-consent tracker detection
  - Branded HTML scorecard renderer (/r/{report_slug}) vs 100/100/100/100 benchmark
  - HMAC-verified inbound webhook handler with strict sms_consent === True Twilio gate
"""

from __future__ import annotations

import hashlib
import hmac
import html
import ipaddress
import json
import socket
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Deque, Dict, List, Optional, Tuple
from urllib.parse import urlparse

BLOCKED_NETWORKS = [
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
]

VENDOR_SIGNATURES: Dict[str, Dict[str, List[str]]] = {
    "legacy_legal_vendors": {
        "FindLaw": ["findlaw.com", "fl-assets", "thomsonreuters.com/findlaw", "powered by findlaw"],
        "Scorpion": ["scorpion.co", "scorpiondesign", "cms.scorpion"],
        "Justia": ["justia.com", "justiacdn"],
        "Elementor": ["elementor-widget", "/wp-content/plugins/elementor/"],
    },
    "accessibility_overlays": {
        "accessiBe": ["acsbapp.com", "accessibe", "acsbscript"],
        "UserWay": ["cdn.userway.org", "userway.org/widget"],
        "AudioEye": ["wsmcdn.audioeye.com", "audioeye.com"],
    },
    "pre_consent_trackers": {
        "Hotjar": ["static.hotjar.com", "script.hotjar.com"],
        "Microsoft Clarity": ["clarity.ms/tag/"],
        "ApexChat": ["apexchat.com", "apex.live"],
        "Ngage": ["ngagelive.com", "messenger.ngageics.com"],
        "Meta Pixel": ["connect.facebook.net/en_US/fbevents.js", "facebook.com/tr?"],
        "TikTok Pixel": ["analytics.tiktok.com/i18n/pixel/"],
    },
}


class SSRFError(ValueError):
    """Raised when a submitted URL violates SSRF hardening rules (maps to HTTP 400)."""


def default_dns_resolver(hostname: str) -> List[str]:
    infos = socket.getaddrinfo(hostname, None)
    return list({info[4][0] for info in infos})


def validate_audit_url(
    raw_url: str,
    resolver: Callable[[str], List[str]] = default_dns_resolver,
) -> str:
    """Validate URL scheme and resolved IPs against private/loopback/reserved CIDRs."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise SSRFError("URL is required")
    parsed = urlparse(raw_url.strip())
    if parsed.scheme not in ("http", "https"):
        raise SSRFError(f"Unsupported scheme: {parsed.scheme!r} (http/https only)")
    if not parsed.hostname:
        raise SSRFError("URL must include a valid hostname")

    hostname = parsed.hostname.lower().rstrip(".")
    if hostname in ("localhost", "localhost.localdomain"):
        raise SSRFError("Loopback hostname rejected")

    # Direct IP literal check before DNS
    ips_to_check: List[str] = []
    try:
        ipaddress.ip_address(hostname)
        ips_to_check = [hostname]
    except ValueError:
        try:
            ips_to_check = resolver(hostname)
        except OSError as exc:
            raise SSRFError(f"DNS resolution failed for {hostname}: {exc}") from exc

    if not ips_to_check:
        raise SSRFError(f"No DNS A/AAAA records resolved for {hostname}")

    for ip_str in ips_to_check:
        ip_obj = ipaddress.ip_address(ip_str)
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved or ip_obj.is_multicast:
            raise SSRFError(f"Resolved IP {ip_str} is in a blocked range")
        for net in BLOCKED_NETWORKS:
            if ip_obj in net:
                raise SSRFError(f"Resolved IP {ip_str} matches blocked CIDR {net}")

    return parsed.geturl()


class SlidingWindowRateLimiter:
    """3 scans/IP/hour sliding window (Redis ZSET semantics)."""

    def __init__(self, max_requests: int = 3, window_seconds: int = 3600):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: Dict[str, Deque[float]] = {}

    def allow(self, client_ip: str, now: Optional[float] = None) -> Tuple[bool, int]:
        ts = time.time() if now is None else now
        bucket = self._hits.setdefault(client_ip, deque())
        cutoff = ts - self.window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= self.max_requests:
            return False, 0
        bucket.append(ts)
        return True, self.max_requests - len(bucket)


class DailySpendCircuitBreaker:
    """Prevents runaway daily API spend across DataForSEO, Gemini, and Twilio."""

    def __init__(self, daily_limits_usd: Dict[str, float]):
        self.daily_limits_usd = dict(daily_limits_usd)
        self.spent_usd: Dict[str, float] = {k: 0.0 for k in daily_limits_usd}

    def try_spend(self, provider: str, amount_usd: float) -> bool:
        limit = self.daily_limits_usd.get(provider, 0.0)
        if self.spent_usd.get(provider, 0.0) + amount_usd > limit:
            return False
        self.spent_usd[provider] = self.spent_usd.get(provider, 0.0) + amount_usd
        return True


@dataclass
class AuditJob:
    job_id: str
    url: str
    priority: str  # "high" | "low"
    email: Optional[str] = None
    name: Optional[str] = None
    created_at: float = field(default_factory=time.time)


class PriorityAuditQueue:
    """High-priority inbound scans always preempt low-priority batch scans.
    Automatically pauses low-priority batch jobs when host free RAM < 1536 MB.
    """

    def __init__(self, min_free_ram_mb: int = 1536):
        self.min_free_ram_mb = min_free_ram_mb
        self.high: Deque[AuditJob] = deque()
        self.low: Deque[AuditJob] = deque()

    def enqueue(self, job: AuditJob) -> None:
        if job.priority == "high":
            self.high.append(job)
        else:
            self.low.append(job)

    def pop_next(self, free_host_ram_mb: int) -> Optional[AuditJob]:
        if self.high:
            return self.high.popleft()
        if free_host_ram_mb < self.min_free_ram_mb:
            return None  # Batch paused to protect existing VPS production apps
        if self.low:
            return self.low.popleft()
        return None


def detect_vendors_and_trackers(dom_html: str, request_urls: List[str]) -> Dict[str, List[str]]:
    """Inspect DOM + pre-consent network requests captured via page.on('request')."""
    haystack = (dom_html + "\n" + "\n".join(request_urls)).lower()
    detected: Dict[str, List[str]] = {cat: [] for cat in VENDOR_SIGNATURES}
    for category, vendors in VENDOR_SIGNATURES.items():
        for vendor_name, patterns in vendors.items():
            if any(p.lower() in haystack for p in patterns):
                detected[category].append(vendor_name)
    return detected


def render_scorecard_html(
    firm_name: str,
    target_url: str,
    report_slug: str,
    scores: Dict[str, int],
    vitals: Dict[str, str],
    wcag_violations: List[Dict[str, str]],
    vendor_flags: Dict[str, List[str]],
) -> Tuple[str, bool]:
    """Render persistent private scorecard HTML vs 100/100/100/100 benchmark.
    Returns (html_string, instant_phone_alert_triggered).
    """
    perf = scores["performance"]
    alert_triggered = perf < 60

    def badge_color(val: int) -> str:
        if val >= 90:
            return "#15803d"
        if val >= 60:
            return "#b45309"
        return "#b91c1c"

    score_cards = ""
    for label, key in [
        ("Performance", "performance"),
        ("Accessibility", "accessibility"),
        ("Best Practices", "best_practices"),
        ("SEO", "seo"),
    ]:
        val = scores[key]
        score_cards += f"""
        <div class="card">
          <div class="label">{label}</div>
          <div class="score" style="color:{badge_color(val)}">{val}<span>/100</span></div>
          <div class="bench">Benchmark: 100/100 (Gap: -{100 - val})</div>
        </div>"""

    wcag_rows = "".join(
        f"<tr><td>{html.escape(v['rule'])}</td><td>{html.escape(v['impact'])}</td>"
        f"<td><code>{html.escape(v['selector'])}</code></td></tr>"
        for v in wcag_violations
    ) or "<tr><td colspan='3'>No WCAG 2.0/2.1/2.2 AA violations detected.</td></tr>"

    flag_items = []
    for cat, items in vendor_flags.items():
        if items:
            pretty_cat = cat.replace("_", " ").title()
            flag_items.append(f"<li><strong>{pretty_cat}:</strong> {html.escape(', '.join(items))}</li>")
    flags_html = "<ul>" + "".join(flag_items) + "</ul>" if flag_items else "<p>No legacy vendor or pre-consent tracker risks flagged.</p>"

    alert_banner = (
        '<div class="alert">INSTANT ALERT TRIGGERED: Mobile performance is under 60 — high-urgency lead routed for immediate phone outreach.</div>'
        if alert_triggered
        else ""
    )

    page = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Website Speed, WCAG & Vendor Audit — {html.escape(firm_name)}</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background:#f8fafc; color:#0f172a; margin:0; padding:32px; }}
    .wrap {{ max-width: 900px; margin: 0 auto; background:#fff; border:1px solid #e2e8f0; border-radius:12px; padding:32px; }}
    h1 {{ margin:0 0 6px; font-size:24px; }}
    .meta {{ color:#475569; font-size:14px; margin-bottom:20px; }}
    .alert {{ background:#fef2f2; border:1px solid #fecaca; color:#991b1b; padding:12px 16px; border-radius:8px; font-weight:600; margin-bottom:20px; }}
    .grid {{ display:grid; grid-template-columns:repeat(4,1fr); gap:14px; margin-bottom:24px; }}
    .card {{ border:1px solid #e2e8f0; border-radius:10px; padding:16px; text-align:center; background:#f8fafc; }}
    .label {{ font-size:13px; color:#475569; margin-bottom:6px; }}
    .score {{ font-size:32px; font-weight:700; }}
    .score span {{ font-size:15px; color:#64748b; font-weight:500; }}
    .bench {{ font-size:12px; color:#64748b; margin-top:4px; }}
    table {{ width:100%; border-collapse:collapse; margin-top:8px; font-size:14px; }}
    th, td {{ border-bottom:1px solid #e2e8f0; text-align:left; padding:10px 8px; }}
    th {{ background:#f1f5f9; }}
    code {{ background:#f1f5f9; padding:2px 6px; border-radius:4px; font-size:12px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>Speed, WCAG &amp; Vendor Audit Scorecard</h1>
    <div class="meta">Firm: <strong>{html.escape(firm_name)}</strong> &middot; URL: {html.escape(target_url)} &middot; Report: <code>/r/{html.escape(report_slug)}</code></div>
    {alert_banner}
    <div class="grid">{score_cards}</div>
    <h3>Core Web Vitals (Mobile Moto G Power, Slow 4G, 4x CPU)</h3>
    <p><strong>LCP:</strong> {html.escape(vitals['lcp'])} &nbsp;|&nbsp; <strong>TBT:</strong> {html.escape(vitals['tbt'])} &nbsp;|&nbsp; <strong>CLS:</strong> {html.escape(vitals['cls'])}</p>
    <h3>WCAG 2.0 / 2.1 / 2.2 AA Violations (axe-core)</h3>
    <table><thead><tr><th>Rule</th><th>Impact</th><th>Failing Selector</th></tr></thead><tbody>{wcag_rows}</tbody></table>
    <h3>Legacy Vendor, Overlay &amp; Pre-Consent Tracker Flags</h3>
    {flags_html}
  </div>
</body>
</html>"""
    return page, alert_triggered


def verify_webhook_hmac(raw_body: bytes, signature_header: str, secret: str) -> bool:
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header.strip())


def handle_inbound_lead_webhook(
    raw_body: bytes,
    signature_header: str,
    webhook_secret: str,
    spend_breaker: DailySpendCircuitBreaker,
) -> Tuple[int, Dict[str, object]]:
    """Module 5 inbound speed-to-lead handler with strict sms_consent === True Twilio gate."""
    if not verify_webhook_hmac(raw_body, signature_header, webhook_secret):
        return 401, {"error": "invalid_hmac_signature"}

    payload = json.loads(raw_body.decode("utf-8"))
    sms_consent = payload.get("sms_consent") is True
    phone = payload.get("phone")
    twilio_dispatched = False

    if sms_consent and phone:
        if spend_breaker.try_spend("twilio", 0.01):
            twilio_dispatched = True

    return 200, {
        "status": "routed",
        "lead_id": str(uuid.uuid4()),
        "resend_email_queued": True,
        "twilio_sms_dispatched": twilio_dispatched,
        "founder_alert_dispatched": True,
    }


def submit_audit_request(
    payload: Dict[str, object],
    client_ip: str,
    rate_limiter: SlidingWindowRateLimiter,
    queue: PriorityAuditQueue,
    resolver: Callable[[str], List[str]] = default_dns_resolver,
    now: Optional[float] = None,
) -> Tuple[int, Dict[str, object]]:
    """POST /api/v1/audit endpoint logic."""
    if not payload.get("turnstile_token"):
        return 400, {"error": "missing_turnstile_token"}

    allowed, remaining = rate_limiter.allow(client_ip, now=now)
    if not allowed:
        return 429, {"error": "rate_limit_exceeded", "limit": "3 scans/IP/hour"}

    try:
        safe_url = validate_audit_url(str(payload.get("url", "")), resolver=resolver)
    except SSRFError as exc:
        return 400, {"error": "ssrf_blocked", "detail": str(exc)}

    job_id = str(uuid.uuid4())
    queue.enqueue(
        AuditJob(
            job_id=job_id,
            url=safe_url,
            priority="high",
            email=str(payload.get("email") or ""),
            name=str(payload.get("name") or ""),
        )
    )
    return 202, {
        "job_id": job_id,
        "status_url": f"/api/v1/audit/{job_id}",
        "rate_limit_remaining": remaining,
    }
