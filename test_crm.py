import json
import re
import sqlite3
import tempfile
import unittest
from datetime import datetime, time, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from app import KOLKATA, create_app


class MockWebhook(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.received.append((self.path, self.headers.get("Authorization"), body))
        self.send_response(self.server.responses.pop(0))
        self.end_headers()

    def log_message(self, format, *args):
        pass


class CRMTest(unittest.TestCase):
    def test_fake_lead_and_mock_webhook(self):
        with tempfile.TemporaryDirectory() as folder, ThreadingHTTPServer(("127.0.0.1", 0), MockWebhook) as mock:
            mock.received = []
            mock.responses = [503, 202]
            thread = Thread(target=mock.serve_forever, daemon=True)
            thread.start()
            try:
                self.exercise_crm(Path(folder) / "test.sqlite3", mock)
            finally:
                mock.shutdown()
                thread.join()

    def exercise_crm(self, database, mock):
        config = {
            "TESTING": True, "DATABASE": database, "API_TOKEN": "fake-inbound-token",
            "WEBHOOK_URL": "", "WEBHOOK_TOKEN": "",
        }
        app = create_app(config)
        client = app.test_client()
        headers = {"Authorization": "Bearer fake-inbound-token"}
        intake = "/api/leads"
        today = datetime.combine(datetime.now(KOLKATA).date(), time.min, KOLKATA)
        payload = {
            "meta_lead_id": "fake-meta-001", "name": "Fake Lead", "source": "instagram",
            "email": "fake@example.invalid", "phone": "+12025550123",
            "submitted_at": today.isoformat(), "form_answers": {"Interest": "Mock demo"},
            "whatsapp_allowed": True,
        }
        self.assertEqual(client.post(intake, json=payload).status_code, 401)
        self.assertEqual(client.post(intake, headers=headers, json=dict(payload, ai_call_allowed="true")).status_code, 400)
        self.assertEqual(client.post(intake, headers=headers, json=dict(payload, submitted_at="2026-11-30")).status_code, 400)
        self.assertEqual(client.post(intake, headers=headers, json=dict(payload, form_answers=[])).status_code, 400)
        saved = client.post(intake, headers=headers, json=payload)
        self.assertEqual(saved.status_code, 201)
        self.assertTrue(saved.json["created"])
        lead_id = saved.json["crm_lead_id"]
        detail = f"/leads/{lead_id}"
        status = f"{intake}/{lead_id}/status"
        settings = client.get("/settings")
        self.assertEqual(settings.status_code, 200)
        self.assertIn(b"CRM endpoints", settings.data)
        with client.session_transaction() as session:
            csrf = session["csrf_token"]
        self.assertIn(b'disabled>Request follow-up', client.get(detail).data)
        self.assertEqual(client.post(detail, data={"note": "Rejected note"}).status_code, 400)
        updated = client.post(detail, data={
            "csrf_token": csrf, "note": "Asked for a callback tomorrow.", "callback_needed": "1",
        })
        self.assertEqual(updated.status_code, 303)
        self.assertEqual(client.post(status, json={"whatsapp_status": "sent"}).status_code, 401)
        sent = client.post(status, headers=headers, json={"whatsapp_status": "sent"})
        self.assertEqual(sent.json["whatsapp_status"], "sent")
        self.assertIn(b'id="delivered">0<', client.get("/").data)
        self.assertEqual(client.post(status, headers=headers, json={"whatsapp_status": "delivered"}).status_code, 200)
        answered = client.post(status, headers=headers, json={"ai_call_status": "answered"})
        self.assertEqual(answered.json["whatsapp_status"], "delivered")
        self.assertEqual(answered.json["ai_call_status"], "answered")
        self.assertEqual(client.post(status, headers=headers, json={"ai_call_status": "unknown"}).status_code, 400)
        oversized_id = 2**63
        self.assertEqual(client.get(f"/leads/{oversized_id}").status_code, 404)
        self.assertEqual(
            client.post(f"{intake}/{oversized_id}/status", headers=headers, json={"ai_call_status": "answered"}).status_code,
            404,
        )

        configured = client.post("/settings", data={
            "csrf_token": csrf, "webhook_url": f"http://127.0.0.1:{mock.server_port}/follow-up",
            "webhook_token": "fake-outbound-token",
        })
        self.assertEqual(configured.status_code, 303)
        self.assertNotIn(b"fake-outbound-token", client.get("/settings").data)
        duplicate = client.post(intake, headers=headers, json=dict(payload, name="Fake Lead Updated"))
        self.assertEqual(duplicate.status_code, 200)
        self.assertEqual(duplicate.json, {"crm_lead_id": lead_id, "created": False})
        self.assertEqual(mock.received, [])
        page = client.get(detail).data
        for expected in (
            b"Fake Lead Updated", b"Mock demo", b"Asked for a callback tomorrow.",
            b"Delivered", b"Answered", b'checked> Callback needed',
        ):
            self.assertIn(expected, page)
        for query in ("Fake Lead", "+12025550123", "fake@example.invalid"):
            result = client.get("/leads", query_string={"q": query, "callback": 1, "whatsapp_status": "delivered"})
            self.assertIn(b"Fake Lead Updated", result.data)
        self.assertNotIn(b"Fake Lead Updated", client.get("/leads?q=%25").data)
        self.assertNotIn(b"Fake Lead Updated", client.get("/leads?ai_call_status=no_answer").data)

        request_id = re.search(rb'name="request_id" value="([^"]+)"', page).group(1).decode()
        form = {"csrf_token": csrf, "request_id": request_id}
        first_request = client.post(f"{detail}/follow-up", data=form, follow_redirects=True)
        self.assertIn(b"Webhook acceptance is unconfirmed", first_request.data)
        self.assertIn(request_id.encode(), first_request.data)
        accepted = client.post(f"{detail}/follow-up", data=form, follow_redirects=True)
        self.assertIn(b"n8n accepted the request.", accepted.data)
        self.assertEqual(client.post(f"{detail}/follow-up", data=form).status_code, 303)
        outbound = ("/follow-up", "Bearer fake-outbound-token", {
            "request_id": request_id, "crm_lead_id": lead_id, "phone": payload["phone"],
            "whatsapp_allowed": True, "ai_call_allowed": False,
        })
        self.assertEqual(mock.received, [outbound, outbound])
        self.assertIn(b"Delivered", accepted.data)
        self.assertIn(b"Answered", accepted.data)

        yesterday = dict(payload, meta_lead_id="fake-yesterday", submitted_at=(today - timedelta(seconds=1)).isoformat())
        self.assertEqual(client.post(intake, headers=headers, json=yesterday).status_code, 201)
        manual = client.post("/leads/new", data={
            "csrf_token": csrf, "name": "Manual Test", "email": "manual@example.invalid",
        }, follow_redirects=True)
        self.assertIn(b"Manual Test", manual.data)
        self.assertIn(b">Manual<", manual.data)

        restarted = create_app(config).test_client()
        dashboard = restarted.get("/").data
        for metric, count in (("total", 3), ("today", 2), ("delivered", 1), ("answered", 1)):
            self.assertIn(f'id="{metric}">{count}<'.encode(), dashboard)
        reopened = restarted.get(detail).data
        self.assertIn(b"n8n accepted the request.", reopened)
        self.assertIn(b"Asked for a callback tomorrow.", reopened)
        self.assertEqual(restarted.get("/", headers={"Host": "outside.example"}).status_code, 400)


class WhatsAppCRMTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config = {
            "TESTING": True, "DATABASE": Path(folder.name) / "test.sqlite3",
            "API_TOKEN": "fake-test-token", "PHONE_REGION": "US", "WEBHOOK_URL": "", "WEBHOOK_TOKEN": "",
        }
        self.headers = {"Authorization": "Bearer fake-test-token"}

    def post(self, endpoint, payload):
        return self.client.post(endpoint, json=payload, headers=self.headers)

    def test_returning_sender_and_duplicate_events(self):
        self.client = create_app(self.config).test_client()
        base = {
            "name": "Ad Test", "source": "facebook", "submitted_at": "2026-11-30T10:00:00+05:30",
            "meta_form_id": "shared-form", "phone": "(202) 555-0123",
        }
        ad_a = dict(base, meta_lead_id="lead-a", meta_ad_id="ad-a", offer_label="Offer A")
        ad_b = dict(base, meta_lead_id="lead-b", meta_ad_id="ad-b", offer_label="Offer B",
                    phone="+1 202-555-0123", ai_call_allowed=True)
        lead_a = self.post("/api/leads", ad_a).json["crm_lead_id"]
        lead_b = self.post("/api/leads", ad_b).json["crm_lead_id"]
        self.assertNotEqual(lead_a, lead_b)
        retry = self.post("/api/leads", dict(base, meta_lead_id="lead-a"))
        self.assertEqual(retry.json, {"crm_lead_id": lead_a, "created": False})
        detail = self.client.get(f"/leads/{lead_a}").data
        for field in (b"ad-a", b"shared-form", b"Offer A", b"Offer B", b"Other enquiries"):
            self.assertIn(field, detail)

        lookup = "/api/leads/lookup"
        sender = {"whatsapp_number": "12025550123"}
        self.assertEqual(self.client.post(lookup, json=sender).status_code, 401)
        self.assertEqual(self.post(lookup, {"whatsapp_number": "invalid"}).status_code, 400)
        found = self.post(lookup, sender).json
        self.assertEqual(found["normalized_phone"], "+12025550123")
        self.assertEqual(
            {(row["crm_lead_id"], row["meta_ad_id"], row["offer_label"]) for row in found["enquiries"]},
            {(lead_a, "ad-a", "Offer A"), (lead_b, "ad-b", "Offer B")},
        )

        inbound = "/api/whatsapp/inbound"
        replies = []
        routes = []

        def handle(message_id, text, number="+12025550123"):
            decision = self.post(inbound, {"whatsapp_number": number, "message_id": message_id, "text": text})
            self.assertEqual(decision.status_code, 200)
            if decision.json.get("reply_text"):
                replies.append(decision.json["reply_text"])
            if decision.json["route"] in {"offer", "human"}:
                routes.append(decision.json["route"])
            return decision.json

        self.assertEqual(self.client.post(inbound, json=sender).status_code, 401)
        greeting = handle("wamid.hi", "Hi,")
        self.assertIn("Hi! Is this about Offer B, Offer A, or something else?", greeting["reply_text"])
        self.client = create_app(self.config).test_client()
        self.assertEqual(handle("wamid.hi", "Hi"), {"duplicate": True, "route": "ignore"})
        self.assertIn("Which enquiry did you mean?", handle("wamid.unclear", "maybe")["reply_text"])
        selected = handle("wamid.pick", "offer a", "202-555-0123")
        self.assertEqual((selected["route"], selected["offer_label"], selected["crm_lead_ids"]), ("offer", "Offer A", [lead_a]))
        self.assertTrue(handle("wamid.pick", "offer a")["duplicate"])
        self.assertEqual(handle("wamid.human", "human")["route"], "human")
        unknown = handle("wamid.unknown", "Hi", "+12025550199")
        self.assertEqual(unknown["reply_text"], "Hi! How can we help you today?")
        self.assertEqual(self.post(lookup, {"whatsapp_number": "+12025550199"}).json["enquiries"], [])

        single = dict(ad_a, meta_lead_id="lead-single", phone="+12025550188")
        self.post("/api/leads", single)
        self.post("/api/leads", dict(single, meta_lead_id="another-lead"))
        self.assertIn("Hi! Are you following up on your enquiry about Offer A?", handle("wamid.single", "Hi", single["phone"])["reply_text"])
        self.assertEqual(handle("wamid.yes", "yes", single["phone"])["route"], "offer")
        self.assertEqual(routes, ["offer", "human", "offer"])
        self.assertEqual(len(replies), 7)
        with sqlite3.connect(self.config["DATABASE"]) as db:
            self.assertEqual(db.execute("SELECT DISTINCT whatsapp_status, ai_call_status FROM leads").fetchall(), [("pending", "pending")])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM followup_requests").fetchone()[0], 0)

    def test_existing_database_is_migrated(self):
        schema = (Path(__file__).parent / "schema.sql").read_text(encoding="utf-8")
        legacy = schema.split("\n    meta_ad_id", 1)[0].removesuffix(",") + "\n);\n" + schema.split(");\n", 1)[1]
        with sqlite3.connect(self.config["DATABASE"]) as db:
            db.executescript(legacy)
            db.execute(
                """
                INSERT INTO leads (meta_lead_id, name, phone, email, source, submitted_at, whatsapp_status, ai_call_status, callback_needed)
                VALUES ('legacy', 'Legacy Test', '(202) 555-0123', '', 'facebook', '2026-11-30T00:00:00.000000+00:00', 'delivered', 'answered', 1)
                """
            )
            db.execute("INSERT INTO notes (lead_id, body, created_at) VALUES (1, 'Existing note', '2026-11-30T00:00:00.000000+00:00')")
        self.client = create_app(self.config).test_client()
        result = self.post("/api/leads/lookup", {"whatsapp_number": "+12025550123"}).json
        self.assertEqual(result["enquiries"][0]["crm_lead_id"], 1)
        self.assertEqual(result["enquiries"][0]["offer_label"], "")
        for text in (b"Legacy Test", b"Existing note", b"Delivered", b"Answered", b'checked> Callback needed'):
            self.assertIn(text, self.client.get("/leads/1").data)


if __name__ == "__main__":
    unittest.main()
