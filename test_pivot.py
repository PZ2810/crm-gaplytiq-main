import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app import create_app, get_db
from pivot import TEMPLATES


class PivotTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.now = datetime(2026, 11, 30, 8, tzinfo=timezone.utc)
        self.app = create_app({
            "TESTING": True, "API_TOKEN": "mock-crm-token", "PHONE_REGION": "IN",
            "DATABASE": Path(directory.name) / "pivot-test.sqlite3", "PIVOT_CLOCK": lambda: self.now,
            "PIVOT_AD_IDS": {"42"}, "PIVOT_JOB_AD_IDS": {"43"}, "PIVOT_DISPATCH_ENABLED": True,
            "PIVOT_WHATSAPP_FIRST": False, "PIVOT_ACCEPT_NEW_WHATSAPP_GREETINGS": False,
            "PIVOT_WHATSAPP_PHONE_NUMBER_ID": "100", "PIVOT_BOOKING_LINK": "https://booking.example.invalid/pivot",
            "PIVOT_BROCHURE_MEDIA_ID": "mock-brochure", "PIVOT_VOICE_URL": "https://voice.example.invalid/call",
            "PIVOT_TEMPLATES": {name: {"name": name, "approved": True, "language": "en_US",
                                      "category": "MARKETING" if name == "pivot_lead_intro" else "UTILITY"}
                                for name in TEMPLATES},
        })
        self.client = self.app.test_client()

    def post(self, route, data):
        result = self.client.post(route, json=data, headers={"Authorization": "Bearer mock-crm-token"})
        self.assertLess(result.status_code, 300, result.get_json())
        return result.get_json()

    def event(self, kind, **data):
        return self.post("/api/pivot/events", {"kind": kind, **data})

    def lead(self, meta_id="lead-1", **data):
        return self.event("lead", meta_lead_id=meta_id, meta_ad_id="42", name="Mock lead",
                          source="facebook", phone="09876543210", submitted_at=self.now.isoformat(),
                          whatsapp_allowed=data.get("whatsapp_allowed", True),
                          ai_call_allowed=data.get("ai_call_allowed", False))

    def message(self, msg_id, text, **data):
        return self.event("message", phone_number_id="100", whatsapp_number=data.get("phone", "+919876543210"),
                          message_id=msg_id, text=text)

    def claim(self):
        return self.post("/api/pivot/dispatch", {})["dispatch"]

    def result(self, dispatch, **data):
        return self.post("/api/pivot/result", {"id": dispatch["id"], "ok": True, **data})

    def drain(self):
        results = []
        while dispatch := self.claim():
            self.result(dispatch, provider_id=f"mock-{dispatch['id']}")
            results.append(dispatch)
        return results

    def booking(self, lead, event_id, status, starts_at, booking_id="slot1", **data):
        return self.event("booking", crm_lead_id=lead, event_id=event_id, status=status, booking_id=booking_id,
                          starts_at=starts_at.isoformat(), occurred_at=data.pop("occurred_at", self.now.isoformat()),
                          **data)

    def voice(self, lead, event_id, outcome, attempt=1, final=False, **data):
        return self.event("voice", crm_lead_id=lead, event_id=event_id, attempt=attempt,
                          outcome=outcome, final_attempt=final, occurred_at=self.now.isoformat(), **data)

    def actions(self):
        return [dispatch["action"] for dispatch in self.drain()]

    def count(self, query, args=()):
        with self.app.app_context():
            return get_db().execute(query, args).fetchone()[0]

    def test_intake_ad_routing_and_voice_consent_are_independent(self):
        self.assertEqual(self.event("lead", meta_ad_id="43"), {"route": "passthrough"})
        initial = self.lead(ai_call_allowed=True, whatsapp_allowed=False)
        retry = self.lead(ai_call_allowed=True, whatsapp_allowed=True)
        self.assertFalse(retry["created"])
        self.assertEqual(initial["crm_lead_id"], retry["crm_lead_id"])
        self.assertEqual(self.count("SELECT whatsapp_allowed FROM leads"), 0)
        self.assertEqual(self.actions(), ["voice"])
        self.assertIsNone(self.claim())
        self.lead("lead-2", ai_call_allowed=False)
        self.assertEqual(self.count("SELECT COUNT(*) FROM pivot_contacts"), 1)
        self.assertEqual(self.count("SELECT COUNT(*) FROM pivot_enquiries"), 2)
        self.assertIsNone(self.claim())

    def test_inbound_greeting_buttons_booking_link_details_and_duplicate(self):
        self.lead()
        self.assertEqual(self.message("greeting", "Hi")["route"], "pivot")
        self.assertTrue(self.message("greeting", "Hi")["duplicate"])
        reply, = self.drain()
        titles = [button["reply"]["title"] for button in reply["body"]["interactive"]["action"]["buttons"]]
        self.assertEqual(titles, ["Send program details", "Book a Pivot Call"])
        self.message("book", "Book a Pivot Call")
        booking, = self.drain()
        self.assertIn("booking.example.invalid/pivot", booking["body"]["text"]["body"])
        self.message("details", "Send program details")
        details, = self.drain()
        self.assertEqual(details["body"]["document"]["id"], "mock-brochure")
        self.assertIn("₹79,999 + GST", details["body"]["document"]["caption"])
        self.assertIsNone(self.claim())

    def test_unknown_senders_and_legacy_buttons(self):
        self.assertEqual(self.message("unknown", "Hi")["route"], "passthrough")
        self.assertEqual(self.message("legacy", "Chat now")["route"], "pivot")
        self.assertEqual(self.actions(), ["reply"])
        self.message("not-now", "Not now")
        reply, = self.drain()
        self.assertEqual(reply["body"]["type"], "document")
        self.assertEqual(self.count("SELECT ai_call_allowed FROM leads"), 0)
        self.app.config["PIVOT_ACCEPT_NEW_WHATSAPP_GREETINGS"] = True
        self.assertEqual(self.message("dedicated", "Hi", phone="+919876543211")["route"], "pivot")
        self.assertEqual(self.actions(), ["reply"])

    def test_both_topics_ask_and_job_passes_through(self):
        self.lead()
        self.post("/api/leads", {
            "meta_lead_id": "job-1", "meta_ad_id": "43", "offer_label": "Job",
            "name": "Same contact", "phone": "+919876543210", "source": "facebook",
            "submitted_at": self.now.isoformat(),
        })
        self.assertEqual(self.message("both", "Hi")["route"], "choose_topic")
        reply, = self.drain()
        self.assertIn("Pivot enquiry or your Job enquiry", reply["body"]["text"]["body"])
        self.assertEqual(self.message("job-topic", "Job")["route"], "passthrough")
        self.assertEqual(self.message("job-question", "Where can I apply?")["route"], "passthrough")
        self.assertEqual(self.message("pivot-topic", "Pivot")["route"], "pivot")
        self.assertEqual(self.actions(), ["reply"])
        self.assertEqual(self.count("SELECT COUNT(*) FROM leads WHERE offer_label = 'Job'"), 1)

    def test_booking_rescheduling_rebooking_join_and_no_show(self):
        lead = self.lead()["crm_lead_id"]
        start = self.now + timedelta(hours=25)
        self.booking(lead, "initial", "confirmed", start, join_url="https://meet.example.invalid/first")
        self.assertTrue(self.booking(lead, "initial", "confirmed", start)["duplicate"])
        self.assertEqual(self.actions(), ["pivot_booking_confirm"])
        self.now += timedelta(minutes=20)
        new_start = start + timedelta(days=2)
        self.booking(lead, "reschedule", "rescheduled", new_start, booking_id="slot2", previous_booking_id="slot1")
        self.now += timedelta(hours=1)
        self.assertIsNone(self.claim())
        self.booking(lead, "rebook", "confirmed", new_start, booking_id="slot2",
                     join_url="https://meet.example.invalid/second", reschedule_url="https://booking.example.invalid/change")
        self.booking(lead, "stale-no-show", "no_show", start, occurred_at=(self.now - timedelta(minutes=2)).isoformat())
        self.assertEqual(self.actions(), ["pivot_booking_confirm"])
        self.message("returning-hi", "Hi")
        reply, = self.drain()
        self.assertIn("Joining details", str(reply["body"]))
        self.message("join", "Joining details")
        reply, = self.drain()
        self.assertIn("meet.example.invalid/second", reply["body"]["text"]["body"])
        self.now = new_start - timedelta(hours=24)
        self.assertEqual(self.actions(), ["pivot_reminder_24h"])
        self.now = new_start - timedelta(hours=1)
        self.assertEqual(self.actions(), ["pivot_reminder_1h"])
        self.now = new_start + timedelta(minutes=5)
        self.booking(lead, "no-show", "no_show", new_start, booking_id="slot2")
        self.assertIsNone(self.claim())
        self.now += timedelta(minutes=10)
        self.assertEqual(self.actions(), ["pivot_no_show"])
        self.assertIsNone(self.claim())

    def test_missed_second_attempt_and_final_delay(self):
        lead = self.lead(ai_call_allowed=True)["crm_lead_id"]
        self.assertEqual(self.actions(), ["voice"])
        self.now += timedelta(minutes=10)
        self.voice(lead, "unreachable-1", "unreachable")
        self.assertIsNone(self.claim())
        self.now += timedelta(minutes=110)
        self.assertEqual(self.actions(), ["pivot_missed_call"])
        self.event("voice_request", crm_lead_id=lead, event_id="retry-2", attempt=2)
        self.assertIsNone(self.claim())
        self.now += timedelta(minutes=10)
        retry = self.claim()
        self.assertEqual(retry["body"]["attempt"], 2)
        self.result(retry, provider_id="call-2")
        self.voice(lead, "unreachable-final", "unreachable", attempt=2, final=True)
        self.now += timedelta(days=2, minutes=-1)
        self.assertIsNone(self.claim())
        self.now += timedelta(minutes=1)
        self.assertEqual(self.actions(), ["pivot_final_attempt"])

    def test_second_attempt_invalidates_existing_missed_call(self):
        lead = self.lead()["crm_lead_id"]
        self.voice(lead, "call-1", "unreachable")
        self.now += timedelta(minutes=30)
        self.voice(lead, "call-2", "attempted", attempt=2)
        self.now += timedelta(hours=2)
        self.assertIsNone(self.claim())

    def test_optout_and_paused_handoff(self):
        lead = self.lead()["crm_lead_id"]
        self.booking(lead, "b1", "confirmed", self.now + timedelta(hours=25))
        self.message("menu", "Hi")
        self.assertEqual(self.message("hand", "I need a refund")["route"], "human")
        self.assertEqual(self.message("paused", "Hi")["route"], "paused")
        self.assertEqual(self.actions(), ["reply"])
        self.assertEqual(self.count("SELECT COUNT(*) FROM notes WHERE body LIKE 'Pivot WhatsApp handoff%'"), 1)
        self.assertEqual(self.message("stop", "STOP")["route"], "opt_out")
        self.assertTrue(self.message("stop", "STOP")["duplicate"])
        self.event("consultant", crm_lead_id=lead, event_id="resolved", resolve_handoff=True)
        self.assertEqual(self.message("after-stop", "Hi")["route"], "opt_out")
        self.now += timedelta(hours=1)
        self.assertIsNone(self.claim())

    def test_whatsapp_first_marketing_approval_cap_and_spacing(self):
        self.app.config["PIVOT_WHATSAPP_FIRST"] = True
        intro = self.app.config["PIVOT_TEMPLATES"]["pivot_lead_intro"]
        intro["approved"] = False
        unapproved = self.lead("without-approval")
        self.assertIsNone(self.claim())
        self.event("consultant", crm_lead_id=unapproved["crm_lead_id"], event_id="close", disposition="closed")
        intro["approved"] = True
        self.lead("whatsapp-first", ai_call_allowed=True)
        self.assertEqual(self.actions(), ["pivot_lead_intro"])
        self.assertIsNone(self.claim())
        self.now += timedelta(minutes=10)
        self.assertEqual(self.actions(), ["voice"])
        self.now += timedelta(minutes=10)
        self.lead("marketing-2")
        self.lead("marketing-3")
        self.assertEqual(self.actions(), ["pivot_lead_intro"])
        self.assertEqual(self.count("SELECT COUNT(*) FROM pivot_outbox WHERE detail = 'Monthly marketing limit'"), 1)

    def test_immediate_call_request_and_consultant_page(self):
        self.app.config["PIVOT_WHATSAPP_FIRST"] = True
        lead = self.lead(ai_call_allowed=True)["crm_lead_id"]
        self.assertEqual(self.actions(), ["pivot_lead_intro"])
        self.assertIsNone(self.claim())
        self.message("call-now", "Call me now")
        self.assertEqual(self.actions(), ["voice"])
        page = self.client.get(f"/leads/{lead}").get_data(as_text=True)
        self.assertIn("Save Pivot update", page)
        self.assertNotIn("Request follow-up", page)

    def test_consultant_triggers_and_receipts(self):
        lead = self.lead()["crm_lead_id"]
        self.event("consultant", crm_lead_id=lead, event_id="interested", disposition="interested", experience_years=9,
                   callback_at=(self.now + timedelta(hours=3)).isoformat())
        self.assertEqual(self.actions(), ["pivot_post_call", "pivot_early_career", "pivot_callback_confirm"])
        self.message("later", "Not right now")
        sent, = self.drain()
        self.assertEqual(sent["action"], "pivot_next_cohort")
        for status in ("delivered", "read"):
            data = {"phone_number_id": "100", "message_id": f"mock-{sent['id']}",
                    "status": status, "occurred_at": self.now.isoformat()}
            self.assertFalse(self.event("receipt", **data)["duplicate"])
            self.assertTrue(self.event("receipt", **data)["duplicate"])
        self.assertEqual(self.count("SELECT COUNT(*) FROM pivot_receipts"), 2)
        self.assertEqual(self.count("SELECT COUNT(*) FROM leads WHERE whatsapp_status = 'delivered'"), 1)

    def test_hindi_ai_allowlist_and_repeated_question(self):
        self.lead()
        question = "शुल्क कितना है?"
        self.message("question", question)
        ai = self.claim()
        self.assertEqual(ai["action"], "ai")
        self.result(ai, labels=["price"], language="hi")
        reply, = self.drain()
        self.assertIn("शुल्क ₹79,999", reply["body"]["text"]["body"])
        self.assertEqual(self.message("repeated", question)["route"], "human")
        self.assertEqual(self.actions(), ["reply"])
        self.assertEqual(self.count("SELECT COUNT(*) FROM pivot_handoffs WHERE reason = 'repeated_question'"), 1)

    def test_enrolment_and_consent_revocation_block_queued_messages(self):
        lead = self.lead()["crm_lead_id"]
        self.event("consultant", crm_lead_id=lead, event_id="i", disposition="interested")
        self.event("consultant", crm_lead_id=lead, event_id="e", disposition="enrolled")
        self.assertIsNone(self.claim())
        self.booking(lead, "b1", "confirmed", self.now + timedelta(hours=26))
        self.event("consultant", crm_lead_id=lead, event_id="revoke", whatsapp_allowed=False)
        self.assertIsNone(self.claim())


if __name__ == "__main__":
    unittest.main()
