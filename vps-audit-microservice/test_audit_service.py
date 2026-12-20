import hashlib
import hmac
import json
import pathlib
import re
import unittest

from audit_service import (
    AuditJob,
    DailySpendCircuitBreaker,
    PriorityAuditQueue,
    SSRFError,
    SlidingWindowRateLimiter,
    detect_vendors_and_trackers,
    handle_inbound_lead_webhook,
    render_scorecard_html,
    submit_audit_request,
    validate_audit_url,
)

HERE = pathlib.Path(__file__).resolve().parent


def fake_public_dns(hostname: str):
    if hostname == "internal.corp":
        return ["10.0.5.12"]
    if hostname == "metadata.local":
        return ["169.254.169.254"]
    return ["93.184.216.34"]


class TestAuditMicroservicePhase1(unittest.TestCase):
    def test_ssrf_blocks_loopback_private_link_local_ipv6_and_bad_schemes(self):
        blocked = [
            "http://127.0.0.1/admin",
            "http://localhost:5678",
            "http://10.0.0.1",
            "http://172.16.0.5",
            "http://192.168.1.10",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]:8081",
            "http://[fc00::1]/",
            "http://internal.corp/secret",
            "http://metadata.local/",
            "file:///etc/passwd",
        ]
        limiter = SlidingWindowRateLimiter(max_requests=50, window_seconds=3600)
        q = PriorityAuditQueue()
        for url in blocked:
            status, body = submit_audit_request(
                {"url": url, "turnstile_token": "ok"},
                client_ip="203.0.113.10",
                rate_limiter=limiter,
                queue=q,
                resolver=fake_public_dns,
            )
            self.assertEqual(status, 400, f"Expected 400 for {url}, got {status}: {body}")
            self.assertEqual(body["error"], "ssrf_blocked")

        # Valid public HTTPS URL succeeds with 202
        status, body = submit_audit_request(
            {"url": "https://example-law-firm.com", "email": "partner@example.com", "turnstile_token": "ok"},
            client_ip="203.0.113.10",
            rate_limiter=limiter,
            queue=q,
            resolver=fake_public_dns,
        )
        self.assertEqual(status, 202)
        self.assertIn("job_id", body)
        self.assertTrue(body["status_url"].startswith("/api/v1/audit/"))

    def test_ip_rate_limiter_enforces_3_scans_per_hour(self):
        limiter = SlidingWindowRateLimiter(max_requests=3, window_seconds=3600)
        q = PriorityAuditQueue()
        t0 = 1_700_000_000.0
        for i in range(3):
            status, _ = submit_audit_request(
                {"url": f"https://firm{i}.example.com", "turnstile_token": "ok"},
                client_ip="198.51.100.7",
                rate_limiter=limiter,
                queue=q,
                resolver=fake_public_dns,
                now=t0 + i * 10,
            )
            self.assertEqual(status, 202)

        # 4th scan within the same hour is blocked with 429
        status, body = submit_audit_request(
            {"url": "https://firm4.example.com", "turnstile_token": "ok"},
            client_ip="198.51.100.7",
            rate_limiter=limiter,
            queue=q,
            resolver=fake_public_dns,
            now=t0 + 60,
        )
        self.assertEqual(status, 429)
        self.assertEqual(body["error"], "rate_limit_exceeded")

    def test_priority_queue_preemption_and_ram_guardrail(self):
        q = PriorityAuditQueue(min_free_ram_mb=1536)
        q.enqueue(AuditJob(job_id="batch-1", url="https://a.example.com", priority="low"))
        q.enqueue(AuditJob(job_id="live-1", url="https://b.example.com", priority="high"))

        # High priority preempts low priority even when RAM is tight (< 1.5 GB)
        nxt = q.pop_next(free_host_ram_mb=1200)
        self.assertIsNotNone(nxt)
        self.assertEqual(nxt.job_id, "live-1")

        # Low-priority batch pauses when free RAM < 1536 MB
        self.assertIsNone(q.pop_next(free_host_ram_mb=1200))

        # Resumes once free RAM recovers >= 1536 MB
        nxt_batch = q.pop_next(free_host_ram_mb=2048)
        self.assertIsNotNone(nxt_batch)
        self.assertEqual(nxt_batch.job_id, "batch-1")

    def test_daily_spend_circuit_breaker(self):
        breaker = DailySpendCircuitBreaker({"dataforseo": 5.0, "gemini": 3.0, "twilio": 2.0})
        self.assertTrue(breaker.try_spend("dataforseo", 3.5))
        self.assertTrue(breaker.try_spend("dataforseo", 1.5))
        self.assertFalse(breaker.try_spend("dataforseo", 0.01))

    def test_vendor_overlay_and_pre_consent_tracker_detection(self):
        dom = '<div class="elementor-widget">Powered by FindLaw</div><script src="https://acsbapp.com/apps/app/dist/js/app.js"></script>'
        reqs = [
            "https://static.hotjar.com/c/hotjar-12345.js",
            "https://connect.facebook.net/en_US/fbevents.js",
            "https://www.scorpion.co/assets/main.js",
        ]
        flags = detect_vendors_and_trackers(dom, reqs)
        self.assertIn("FindLaw", flags["legacy_legal_vendors"])
        self.assertIn("Scorpion", flags["legacy_legal_vendors"])
        self.assertIn("Elementor", flags["legacy_legal_vendors"])
        self.assertIn("accessiBe", flags["accessibility_overlays"])
        self.assertIn("Hotjar", flags["pre_consent_trackers"])
        self.assertIn("Meta Pixel", flags["pre_consent_trackers"])

    def test_scorecard_rendering_and_sub_60_alert(self):
        html_out, alerted = render_scorecard_html(
            firm_name="Apex Injury Law LLP",
            target_url="https://apexinjurylaw.example.com",
            report_slug="apex-injury-20261220",
            scores={"performance": 42, "accessibility": 71, "best_practices": 83, "seo": 88},
            vitals={"lcp": "5.8 s", "tbt": "890 ms", "cls": "0.24"},
            wcag_violations=[
                {"rule": "color-contrast", "impact": "serious", "selector": "header .cta-btn"},
                {"rule": "image-alt", "impact": "critical", "selector": "img.hero-banner"},
            ],
            vendor_flags={
                "legacy_legal_vendors": ["FindLaw"],
                "accessibility_overlays": ["accessiBe"],
                "pre_consent_trackers": ["Hotjar", "Meta Pixel"],
            },
        )
        self.assertTrue(alerted)
        self.assertIn("INSTANT ALERT TRIGGERED", html_out)
        self.assertIn("100/100", html_out)
        self.assertIn("FindLaw", html_out)
        (HERE / "sample_scorecard.html").write_text(html_out, encoding="utf-8")

    def test_inbound_webhook_hmac_and_strict_sms_consent(self):
        secret = "test-webhook-secret"
        breaker = DailySpendCircuitBreaker({"twilio": 1.0})

        # Bad HMAC -> 401
        raw_no_consent = json.dumps({"email": "lead@firm.com", "phone": "+15550100", "sms_consent": False}).encode()
        code, _ = handle_inbound_lead_webhook(raw_no_consent, "bad-sig", secret, breaker)
        self.assertEqual(code, 401)

        # Valid HMAC + sms_consent=False -> Twilio MUST NOT fire
        sig1 = hmac.new(secret.encode(), raw_no_consent, hashlib.sha256).hexdigest()
        code, body = handle_inbound_lead_webhook(raw_no_consent, sig1, secret, breaker)
        self.assertEqual(code, 200)
        self.assertFalse(body["twilio_sms_dispatched"])

        # Valid HMAC + sms_consent=True -> Twilio fires
        raw_consent = json.dumps({"email": "lead@firm.com", "phone": "+15550100", "sms_consent": True}).encode()
        sig2 = hmac.new(secret.encode(), raw_consent, hashlib.sha256).hexdigest()
        code, body = handle_inbound_lead_webhook(raw_consent, sig2, secret, breaker)
        self.assertEqual(code, 200)
        self.assertTrue(body["twilio_sms_dispatched"])

    def test_docker_compose_memory_ceiling_and_loopback_isolation(self):
        compose_text = (HERE / "docker-compose.yml").read_text(encoding="utf-8")
        # Sum all mem_limit values in MB and confirm <= 5120 MB (5.0 GB cap)
        limits = [int(m) for m in re.findall(r"mem_limit:\s*(\d+)m", compose_text)]
        self.assertEqual(len(limits), 5)
        self.assertLessEqual(sum(limits), 5120, f"Total mem_limit {sum(limits)}m exceeds 5.0 GB cap")
        # Confirm Chromium crash prevention + non-root + loopback-only bindings
        self.assertIn('shm_size: "1gb"', compose_text)
        self.assertIn("--disable-dev-shm-usage", compose_text)
        self.assertNotIn('"80:', compose_text)
        self.assertNotIn('"443:', compose_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
