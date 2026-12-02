"""Regression tests for Phase 1 P0 bug and P1 security hardening fixes."""

import json
import os
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import demo_server
from phone_agent.agent.gemini_client import Gemini2FlashClient
from phone_agent.agent.voice_agent import VoiceDispatchAgent
from phone_agent.database import DB
from phone_agent.integrations.stripe_payments import StripePaymentEngine
from phone_agent.models import ServiceBooking, UrgencyLevel


class TestPhase1Hardening(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), demo_server.DemoRequestHandler)
        cls.server.RequestHandlerClass.log_message = lambda *a, **k: None
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        demo_server.DEMO_CALL_RATE_LIMIT_IP.clear()
        demo_server.DEMO_CALL_RATE_LIMIT_PHONE.clear()
        with demo_server._TWILIO_SESSIONS_LOCK:
            demo_server.TWILIO_SESSIONS.clear()
            demo_server.TWILIO_SESSION_TIMESTAMPS.clear()

    def _post(self, path, payload, content_type="application/json", headers=None):
        req_headers = {"Content-Type": content_type}
        if headers:
            req_headers.update(headers)
        if content_type == "application/json":
            data = json.dumps(payload).encode("utf-8")
        else:
            data = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(self.base_url + path, data=data, headers=req_headers)
        try:
            with self.opener.open(req, timeout=15) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")

    def _get(self, path):
        req = urllib.request.Request(self.base_url + path)
        try:
            with self.opener.open(req, timeout=15) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", errors="replace")

    def test_voice_agent_populates_session_emergency_triage(self):
        """P0 #1: triage_case_id must populate session.emergency_triage."""
        DB.reset()
        agent = VoiceDispatchAgent()
        session = agent.create_session()
        with patch("phone_agent.integrations.calendar_sync.CALENDAR_SYNC.send_emergency_contractor_alert", return_value={}):
            agent.process_caller_turn(
                session,
                "Help! I smell burning plastic coming from my breaker panel in the basement!",
            )
        self.assertIsNotNone(session.emergency_triage)
        self.assertTrue(session.emergency_triage.triage_case_id.startswith("EMERG-"))

    def test_gemini_live_api_sends_tool_response_as_user_role(self):
        """P0 #2: Gemini REST API functionResponse parts must use role='user', not 'model'."""
        client = Gemini2FlashClient(api_key="fake-live-key-1234567890")
        captured = {}

        class FakeResp:
            status_code = 200
            text = ""

            def json(self):
                return {"candidates": [{"content": {"parts": [{"text": "All set."}]}}]}

        def fake_post(url, headers=None, json=None, timeout=15):
            captured["payload"] = json
            return FakeResp()

        history = [
            {"role": "user", "content": "Check availability tomorrow"},
            {"role": "model", "content": "", "tool_calls": [{"name": "check_calendar_availability", "args": {"target_date": "tomorrow"}}]},
            {"role": "tool", "content": "", "tool_results": [{"name": "check_calendar_availability", "result": {"status": "AVAILABLE"}}]},
        ]
        with patch("phone_agent.agent.gemini_client.requests.post", side_effect=fake_post):
            res = client._call_real_gemini_api(history, "System prompt")

        self.assertEqual(res["text"], "All set.")
        contents = captured["payload"]["contents"]
        self.assertEqual(len(contents), 3)
        self.assertEqual(contents[0]["role"], "user")
        self.assertEqual(contents[1]["role"], "model")
        self.assertEqual(contents[2]["role"], "user")
        self.assertIn("functionResponse", contents[2]["parts"][0])

    def test_stripe_capture_untracked_intent_no_keyerror_and_zero_fee_guard(self):
        """P0 #3: Untracked intent capture initializes metadata; $0 hold sets 0 application_fee_amount."""
        engine = StripePaymentEngine(secret_key="mock_test_key")
        captured = engine.capture_dispatch_fee("pi_never_seen_before_999")
        self.assertEqual(captured["status"], "succeeded")
        self.assertIn("captured_at", captured["metadata"])

        free_hold = engine.create_dispatch_hold(
            customer_id="cus_free_ev",
            amount_cents=0,
            booking_id="ZM-FREE-1",
        )
        self.assertEqual(free_hold["application_fee_amount"], 0)

    def test_call_demo_rejects_empty_captcha(self):
        """P1: Omitting or sending empty captcha_answer must return HTTP 400."""
        status, body = self._post(
            "/api/call-demo",
            {"phone": "(856) 555-0142", "consent": True, "captcha_answer": ""},
        )
        self.assertEqual(status, 400)
        self.assertIn("verification", body.lower())

        status_missing, _ = self._post(
            "/api/call-demo",
            {"phone": "(856) 555-0142", "consent": True},
        )
        self.assertEqual(status_missing, 400)

        # Valid submission with X-Forwarded-For succeeds
        status_ok, body_ok = self._post(
            "/api/call-demo",
            {"phone": "(856) 555-0142", "consent": True, "captcha_answer": "7"},
            headers={"X-Forwarded-For": "203.0.113.42, 10.0.0.1"},
        )
        self.assertEqual(status_ok, 200)
        self.assertIn("203.0.113.42", demo_server.DEMO_CALL_RATE_LIMIT_IP)

    def test_work_order_escapes_xss_payloads(self):
        """P1: Printable work order HTML must escape attacker-supplied HTML/JS."""
        xss_booking = ServiceBooking(
            confirmation_id="ZM-XSS-999",
            customer_name='<script>alert("xss")</script>',
            phone_number="(555) 222-3333",
            service_address='<img src=x onerror=alert(1)>',
            slot_date="2026-12-03",
            slot_time="08:00 AM - 12:00 PM",
            issue_description="<b>Panel check</b>",
            service_type="repair",
            urgency_level=UrgencyLevel.STANDARD,
            assigned_technician="Dave Miller",
            dispatch_fee=89.0,
            status="CONFIRMED",
        )
        rendered = demo_server.render_printable_work_order_html(xss_booking, "shop@example.com")
        self.assertNotIn('<script>alert("xss")</script>', rendered)
        self.assertNotIn("<img src=x onerror=alert(1)>", rendered)
        self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", rendered)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", rendered)

    def test_twilio_twiml_uses_relative_gather_and_isolates_call_sids(self):
        """P0 #4 & #5: TwiML uses relative /api/twilio/gather and isolates concurrent CallSids."""
        status_v1, twiml_v1 = self._post(
            "/api/twilio/voice",
            {"CallSid": "CA_CALL_A", "From": "+18565550111"},
            content_type="application/x-www-form-urlencoded",
        )
        self.assertEqual(status_v1, 200)
        self.assertIn('action="/api/twilio/gather"', twiml_v1)
        self.assertNotIn("zeromissdispatch.com", twiml_v1)

        # Start a second concurrent call
        status_v2, _ = self._post(
            "/api/twilio/voice",
            {"CallSid": "CA_CALL_B", "From": "+16095550222"},
            content_type="application/x-www-form-urlencoded",
        )
        self.assertEqual(status_v2, 200)

        with patch("phone_agent.integrations.calendar_sync.CALENDAR_SYNC.send_emergency_contractor_alert", return_value={}):
            self._post(
                "/api/twilio/gather",
                {"CallSid": "CA_CALL_A", "SpeechResult": "I smell burning plastic in my basement panel"},
                content_type="application/x-www-form-urlencoded",
            )
            self._post(
                "/api/twilio/gather",
                {"CallSid": "CA_CALL_B", "SpeechResult": "I want a Level 2 Tesla charger quote"},
                content_type="application/x-www-form-urlencoded",
            )

        sess_a = demo_server.TWILIO_SESSIONS["CA_CALL_A"]
        sess_b = demo_server.TWILIO_SESSIONS["CA_CALL_B"]
        self.assertIsNot(sess_a, sess_b)
        self.assertIn("triage_fire_shock_emergency", sess_a.tools_invoked)
        self.assertNotIn("triage_fire_shock_emergency", sess_b.tools_invoked)
        self.assertIn("check_calendar_availability", sess_b.tools_invoked)

    def test_assets_blocks_traversal(self):
        """P1: /assets/ blocks directory traversal outside assets/."""
        status, _ = self._get("/assets/../demo_server.py")
        self.assertEqual(status, 404)
        status_enc, _ = self._get("/assets/%2e%2e/demo_server.py")
        self.assertEqual(status_enc, 404)


if __name__ == "__main__":
    unittest.main()
