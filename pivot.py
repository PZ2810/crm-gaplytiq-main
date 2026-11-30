"""Pivot event routing and durable outreach queue for the local CRM."""

import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from whatsapp import reply_key


KOLKATA = ZoneInfo("Asia/Kolkata")
TEMPLATES = (
    "pivot_lead_intro", "pivot_booking_confirm", "pivot_reminder_24h", "pivot_reminder_1h",
    "pivot_missed_call", "pivot_final_attempt", "pivot_callback_confirm", "pivot_no_show",
    "pivot_post_call", "pivot_next_cohort", "pivot_early_career",
)
FACTS = {
    "duration": ("Pivot runs for 12 weeks.", "Pivot 12 हफ़्तों का कार्यक्रम है।"),
    "format": ("Sessions are live online.", "सत्र लाइव ऑनलाइन होते हैं।"),
    "experience": ("Pivot is for professionals with 10+ years of experience.",
                   "Pivot कम से कम 10 साल के अनुभव वाले पेशेवरों के लिए है।"),
    "schedule": ("Plan for 6–8 hours a week.", "हर हफ़्ते 6–8 घंटे देने होंगे।"),
    "seats": ("The cohort has 15 seats.", "इस बैच में 15 सीटें हैं।"),
    "price": ("The fee is ₹79,999 + GST. EMI is available.", "शुल्क ₹79,999 + GST है। EMI उपलब्ध है।"),
    "outcomes": ("We cannot promise a job, interview, or placement.",
                 "हम नौकरी, इंटरव्यू या प्लेसमेंट की गारंटी नहीं देते।"),
}
SUMMARY = (" ".join(fact[0] for key, fact in FACTS.items() if key != "outcomes"),
           " ".join(fact[1] for key, fact in FACTS.items() if key != "outcomes"))
MISSING = object()


def timestamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def event_time(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is None:
            raise ValueError
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Use an ISO 8601 timestamp with a timezone.") from None


def safe_url(value):
    if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
        return ""
    try:
        parsed = urlsplit(value)
        if parsed.scheme == "https" and parsed.hostname and parsed.username is None:
            return value
    except ValueError:
        pass
    return ""


def require_text(data, key, maximum=200):
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"{key} must be a non-empty string of at most {maximum} characters.")
    return value.strip()


def tracked(db, lead_id):
    return db.execute("""
        SELECT p.*, l.meta_lead_id, l.name, l.submitted_at, l.whatsapp_allowed, l.ai_call_allowed, c.opted_out_at
        FROM pivot_enquiries p JOIN leads l ON l.id = p.lead_id LEFT JOIN pivot_contacts c ON c.phone = p.phone
        WHERE p.lead_id = ?
    """, (lead_id,)).fetchone()


def ensure_contact(db, phone):
    db.execute("INSERT OR IGNORE INTO pivot_contacts (phone) VALUES (?)", (phone,))


def queue(db, lead, action, key, due, **payload):
    if lead["phone"]:
        db.execute("""
            INSERT OR IGNORE INTO pivot_outbox (dedupe_key, lead_id, phone, action, payload, due_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (f"{lead['lead_id']}:{action}:{key}", lead["lead_id"], lead["phone"], action,
              json.dumps(payload, ensure_ascii=False), timestamp(due)))


def track_intake(db, lead_id, config, now, *, schedule=True):
    lead = db.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
    if lead["meta_ad_id"] not in config["PIVOT_AD_IDS"] and tracked(db, lead_id) is None:
        return False
    phone = lead["normalized_phone"]
    if phone:
        ensure_contact(db, phone)
    db.execute("UPDATE leads SET offer_label = 'Pivot' WHERE id = ?", (lead_id,))
    inserted = db.execute("INSERT OR IGNORE INTO pivot_enquiries (lead_id, phone) VALUES (?, ?)",
                          (lead_id, phone)).rowcount
    if inserted and schedule:
        enquiry = tracked(db, lead_id)
        intro = config["PIVOT_WHATSAPP_FIRST"] and bool(lead["whatsapp_allowed"])
        if intro:
            queue(db, enquiry, "pivot_lead_intro", "intake", now)
        if lead["ai_call_allowed"]:
            queue(db, enquiry, "voice", "intake", now, after_intro=intro)
    elif not inserted and phone != tracked(db, lead_id)["phone"]:
        db.execute("UPDATE pivot_enquiries SET phone = ? WHERE lead_id = ?", (phone, lead_id))
        db.execute("UPDATE pivot_outbox SET state = 'cancelled' WHERE lead_id = ? AND state = 'queued'",
                   (lead_id,))
    return True


def mark_event(db, kind, event_id, now):
    return bool(db.execute("INSERT OR IGNORE INTO pivot_events VALUES (?, ?, ?)",
                           (kind, event_id, timestamp(now))).rowcount)


def store_receipt(db, data, now):
    message_id = require_text(data, "message_id", 512)
    status = require_text(data, "status")
    if status not in {"sent", "delivered", "read", "failed"}:
        return {"route": "passthrough"}
    occurred_at = event_time(data.get("occurred_at"))
    created = db.execute("INSERT OR IGNORE INTO pivot_receipts VALUES (?, ?, ?)",
                         (message_id, status, timestamp(occurred_at))).rowcount
    update_whatsapp_status(db, message_id)
    return {"route": "receipt", "duplicate": not bool(created)}


def update_whatsapp_status(db, message_id):
    row = db.execute("""
        SELECT sent.lead_id FROM pivot_outbox sent WHERE sent.provider_id = ? AND sent.action <> 'voice'
        AND NOT EXISTS (
            SELECT 1 FROM pivot_outbox newer WHERE newer.lead_id = sent.lead_id AND newer.action <> 'voice'
            AND newer.provider_id IS NOT NULL AND (newer.claimed_at, newer.id) > (sent.claimed_at, sent.id)
        )
    """, (message_id,)).fetchone()
    if row:
        latest = db.execute("""
            SELECT status FROM pivot_receipts WHERE message_id = ?
            ORDER BY occurred_at DESC, CASE status WHEN 'read' THEN 3 WHEN 'delivered' THEN 2 ELSE 1 END DESC
            LIMIT 1
        """, (message_id,)).fetchone()
        status = latest["status"] if latest else "sent"
        db.execute("UPDATE leads SET whatsapp_status = ? WHERE id = ?",
                   ("delivered" if status == "read" else status, row["lead_id"]))


def update_booking(db, lead, data, event_id, now):
    booking_id = require_text(data, "booking_id")
    status = require_text(data, "status")
    if status not in {"confirmed", "rescheduled", "cancelled", "no_show", "completed"}:
        raise ValueError("Invalid booking status.")
    occurred_at = event_time(data.get("occurred_at"))
    occurred = timestamp(occurred_at)
    if lead["booking_updated_at"] and occurred < lead["booking_updated_at"]:
        return
    booking_at = timestamp(event_time(data["starts_at"])) if "starts_at" in data else None
    same_booking = lead["booking_id"] == booking_id
    if status == "confirmed":
        if booking_at is None:
            raise ValueError("starts_at is required for confirmed bookings.")
        if same_booking and booking_at == lead["booking_at"] and lead["booking_status"] == "confirmed":
            db.execute("""UPDATE pivot_enquiries SET booking_updated_at = ?, join_url = ?, reschedule_url = ?
                          WHERE lead_id = ?""",
                       (occurred, safe_url(data.get("join_url")) or lead["join_url"],
                        safe_url(data.get("reschedule_url")) or lead["reschedule_url"], lead["lead_id"]))
            return
    elif status == "rescheduled" and data.get("previous_booking_id") == lead["booking_id"] and lead["booking_id"]:
        pass
    elif not same_booking or (booking_at and status != "rescheduled" and booking_at != lead["booking_at"]):
        return
    if status == "no_show" and lead["booking_status"] != "confirmed":
        return
    old_slot = lead["booking_at"] if same_booking else None
    slot = booking_at or old_slot
    revision = lead["booking_revision"] if status == "no_show" else event_id
    db.execute("""
        UPDATE pivot_enquiries SET booking_id = ?, booking_status = ?, booking_at = ?,
            booking_revision = ?, booking_updated_at = ?, join_url = ?, reschedule_url = ? WHERE lead_id = ?
    """, (booking_id, status, slot, revision, occurred, safe_url(data.get("join_url")),
          safe_url(data.get("reschedule_url")), lead["lead_id"]))
    db.execute("""
        UPDATE pivot_outbox SET state = 'cancelled' WHERE lead_id = ? AND state = 'queued'
        AND action IN ('pivot_booking_confirm', 'pivot_reminder_24h', 'pivot_reminder_1h', 'pivot_no_show')
    """, (lead["lead_id"],))
    if status == "confirmed":
        start = event_time(slot)
        if start > now:
            queue(db, lead, "pivot_booking_confirm", revision, now, revision=revision)
        for hours in (24, 1):
            due = start - timedelta(hours=hours)
            if due >= now:
                queue(db, lead, f"pivot_reminder_{hours}h", revision, due, revision=revision)
    elif status == "no_show" and slot:
        queue(db, lead, "pivot_no_show", revision, max(now, event_time(slot) + timedelta(minutes=15)),
              revision=revision)


def update_voice(db, lead, data, event_id, now):
    attempt = data.get("attempt")
    outcome = require_text(data, "outcome")
    final = data.get("final_attempt", False)
    if type(attempt) is not int or not 1 <= attempt <= 100 or type(final) is not bool:
        raise ValueError("attempt must be a positive attempt number and final_attempt a Boolean.")
    if outcome not in {"attempted", "unreachable", "answered", "failed"}:
        raise ValueError("Invalid voice outcome.")
    occurred_at = event_time(data.get("occurred_at"))
    if attempt < lead["call_attempt"] or (attempt == lead["call_attempt"] and
            (lead["call_outcome"] == "answered" or
             (lead["call_occurred_at"] and timestamp(occurred_at) < lead["call_occurred_at"]) or
             (lead["call_outcome"] == outcome and bool(lead["final_attempt"]) == final) or
             (outcome == "attempted" and lead["call_outcome"] != "attempted"))):
        return
    db.execute("""UPDATE pivot_enquiries SET call_attempt = ?, call_outcome = ?, call_revision = ?,
                  final_attempt = ?, call_occurred_at = ? WHERE lead_id = ?""",
               (attempt, outcome, event_id, final, timestamp(occurred_at), lead["lead_id"]))
    call_status = {"attempted": "pending", "unreachable": "no_answer"}.get(outcome, outcome)
    db.execute("UPDATE leads SET ai_call_status = ? WHERE id = ?", (call_status, lead["lead_id"]))
    if attempt == 1 and outcome == "unreachable" and not final:
        queue(db, lead, "pivot_missed_call", event_id,
              max(now, event_time(lead["submitted_at"]) + timedelta(hours=2)), revision=event_id)
    if final and outcome in {"unreachable", "failed"}:
        queue(db, lead, "pivot_final_attempt", event_id, max(now, occurred_at + timedelta(days=2)),
              revision=event_id)


def request_voice_retry(db, lead, data, event_id, now):
    attempt = data.get("attempt")
    if type(attempt) is not int or not 2 <= attempt <= 100:
        raise ValueError("A voice retry needs an attempt number of at least 2.")
    due = event_time(data["not_before"]) if "not_before" in data else now
    if (attempt == lead["call_attempt"] + 1 and lead["call_outcome"] in {"unreachable", "failed"}
            and not lead["final_attempt"] and lead["ai_call_allowed"]):
        queue(db, lead, "voice", f"attempt:{attempt}", max(now, due), attempt=attempt)


def update_consultant(db, lead, data, event_id, now):
    for field in ("whatsapp_allowed", "ai_call_allowed"):
        if field in data and type(data[field]) is not bool:
            raise ValueError(f"{field} must be a Boolean.")
    if "whatsapp_allowed" in data or "ai_call_allowed" in data:
        db.execute("""UPDATE leads SET whatsapp_allowed = COALESCE(?, whatsapp_allowed),
                      ai_call_allowed = COALESCE(?, ai_call_allowed) WHERE id = ?""",
                   (data.get("whatsapp_allowed"), data.get("ai_call_allowed"), lead["lead_id"]))
    disposition = data.get("disposition")
    if disposition is not None:
        if not isinstance(disposition, str) or disposition not in {
                "open", "interested", "enrolled", "not_now", "schedule_conflict", "closed"}:
            raise ValueError("Invalid consultant disposition.")
        if disposition != lead["disposition"]:
            db.execute("UPDATE pivot_enquiries SET disposition = ? WHERE lead_id = ?", (disposition, lead["lead_id"]))
            if disposition == "interested":
                queue(db, lead, "pivot_post_call", "interested", now)
            elif disposition in {"not_now", "schedule_conflict"}:
                queue(db, lead, "pivot_next_cohort", "deferred", now)
    experience = data.get("experience_years", MISSING)
    if experience is not MISSING:
        if experience is not None and (type(experience) not in {int, float} or not 0 <= experience <= 100):
            raise ValueError("experience_years must be null or a number from 0 to 100.")
        db.execute("UPDATE pivot_enquiries SET experience_years = ? WHERE lead_id = ?",
                   (experience, lead["lead_id"]))
        if experience is not None and experience < 10:
            queue(db, lead, "pivot_early_career", "experience", now)
    if "callback_at" in data:
        callback_at = event_time(data["callback_at"]) if data["callback_at"] is not None else None
        value = timestamp(callback_at) if callback_at else None
        if value != lead["callback_at"]:
            db.execute("UPDATE pivot_enquiries SET callback_at = ?, callback_revision = ? WHERE lead_id = ?",
                       (value, event_id, lead["lead_id"]))
            if callback_at and callback_at > now:
                queue(db, lead, "pivot_callback_confirm", event_id, now, revision=event_id)
    if data.get("resolve_handoff") is True and lead["phone"]:
        db.execute("UPDATE pivot_handoffs SET resolved_at = ? WHERE phone = ? AND resolved_at IS NULL",
                   (timestamp(now), lead["phone"]))
        db.execute("UPDATE pivot_contacts SET handoff_id = NULL, last_question = NULL WHERE phone = ?",
                   (lead["phone"],))


def apply_event(db, kind, data, now):
    handlers = {"booking": update_booking, "voice": update_voice, "voice_request": request_voice_retry,
                "consultant": update_consultant}
    if kind not in handlers:
        raise ValueError("Unknown Pivot event type.")
    event_id = require_text(data, "event_id", 512)
    lead_id = data.get("crm_lead_id")
    if type(lead_id) is not int or not 0 < lead_id < 2**63:
        meta_id = require_text(data, "meta_lead_id")
        row = db.execute("SELECT id FROM leads WHERE meta_lead_id = ?", (meta_id,)).fetchone()
        lead_id = row["id"] if row else 0
    lead = tracked(db, lead_id)
    if lead is None:
        return {"route": "passthrough"}
    if not mark_event(db, kind, event_id, now):
        return {"duplicate": True, "route": "ignore"}
    handlers[kind](db, lead, data, event_id, now)
    return {"duplicate": False, "route": "pivot", "crm_lead_id": lead_id}


HANDOFF_PATTERN = re.compile(
    r"\b(human|agent|consultant|person|discount|coupon|refund|payment|paid|chargeback|complaint|"
    r"fraud|scam|harass\w*|abus\w*|threat\w*|emergency|suicid\w*|self.harm|lawyer|legal|laid off|layoff)\b|"
    r"इंसान|कंसल्टेंट|सलाहकार|छूट|रिफंड|भुगतान|शिकायत|धोखा|आपात|आत्महत्या"
)
GREETINGS = {"hi", "hello", "hey", "hiya", "namaste", "नमस्ते", "हाय", "हैलो"}
PIVOT_GREETINGS = {"pivot", "pivot enquiry", "pivot program", "पिवट", "chat now", "start chat", "chat"}


def open_handoff(db, lead, reason, message, now):
    updated = db.execute("SELECT handoff_id FROM pivot_contacts WHERE phone = ?", (lead["phone"],)).fetchone()
    if updated["handoff_id"] is not None:
        return
    row = db.execute("""
        INSERT INTO pivot_handoffs (phone, lead_id, reason, message, created_at) VALUES (?, ?, ?, ?, ?)
    """, (lead["phone"], lead["lead_id"], reason, message, timestamp(now)))
    db.execute("UPDATE pivot_contacts SET handoff_id = ? WHERE phone = ?", (row.lastrowid, lead["phone"]))
    db.execute("UPDATE leads SET callback_needed = 1 WHERE id = ?", (lead["lead_id"],))
    db.execute("INSERT INTO notes (lead_id, body, created_at) VALUES (?, ?, ?)",
               (lead["lead_id"], f"Pivot WhatsApp handoff ({reason}): {message}", timestamp(now)))
    db.execute("""
        UPDATE pivot_outbox SET state = 'cancelled' WHERE phone = ? AND state = 'queued'
        AND (action IN ('voice', 'ai', 'reply') OR marketing = 1)
    """, (lead["phone"],))
    hindi = bool(re.search(r"[\u0900-\u097f]", message))
    queue(db, lead, "reply", f"handoff:{row.lastrowid}", now, handoff_id=row.lastrowid,
          text=("हमारे एक सलाहकार आपको यहाँ जवाब देंगे।" if hindi
                else "I'll have one of our consultants reply to you here shortly."))


def inbound(db, phone, message_id, message, config, now, occurred_at=None):
    """Return None when the caller should continue its existing non-Pivot route."""
    enquiries = db.execute("""
        SELECT p.*, l.submitted_at FROM pivot_enquiries p JOIN leads l ON l.id = p.lead_id
        WHERE p.phone = ? ORDER BY l.submitted_at DESC, p.lead_id DESC
    """, (phone,)).fetchall()
    answer = reply_key(message)
    contact = db.execute("SELECT * FROM pivot_contacts WHERE phone = ?", (phone,)).fetchone()
    if answer in {"stop", "unsubscribe", "opt out", "opt-out", "बंद", "बंद करें", "मैसेज बंद करें"}:
        ensure_contact(db, phone)
        db.execute("UPDATE pivot_contacts SET opted_out_at = COALESCE(opted_out_at, ?) WHERE phone = ?",
                   (timestamp(now), phone))
        db.execute("""UPDATE pivot_outbox SET state = 'cancelled' WHERE phone = ? AND state = 'queued'
                      AND action <> 'voice'""", (phone,))
        if not enquiries:
            return None
        created = db.execute("INSERT OR IGNORE INTO whatsapp_events VALUES (?)", (message_id,)).rowcount
        return {"route": "opt_out" if created else "ignore", "duplicate": not bool(created)}
    new_greeting = config["PIVOT_ACCEPT_NEW_WHATSAPP_GREETINGS"] and answer in GREETINGS
    if not enquiries and (new_greeting or answer in {"chat now", "start chat", "book a pivot call"} or
                          bool(re.search(r"\bpivot\b|पिवट", answer))) and not (
                              contact and contact["opted_out_at"]):
        if db.execute("SELECT 1 FROM whatsapp_events WHERE message_id = ?", (message_id,)).fetchone():
            return {"route": "ignore", "duplicate": True}
        ensure_contact(db, phone)
        created = db.execute("""
            INSERT INTO leads (name, phone, email, source, submitted_at, offer_label, normalized_phone)
            VALUES ('WhatsApp enquiry', ?, '', 'manual', ?, 'Pivot', ?)
        """, (phone, timestamp(now), phone))
        db.execute("INSERT INTO pivot_enquiries (lead_id, phone) VALUES (?, ?)", (created.lastrowid, phone))
        enquiries = [tracked(db, created.lastrowid)]
        contact = db.execute("SELECT * FROM pivot_contacts WHERE phone = ?", (phone,)).fetchone()
    if not enquiries:
        return None
    has_job = db.execute("""
        SELECT 1 FROM leads WHERE normalized_phone = ?
        AND (LOWER(offer_label) IN ('job', 'jobs', 'job automation') OR meta_ad_id IN (
            SELECT value FROM json_each(?)
        )) LIMIT 1
    """, (phone, json.dumps(sorted(config["PIVOT_JOB_AD_IDS"])))).fetchone() is not None
    explicit_job = answer in {"job", "jobs", "job enquiry", "job application", "जॉब", "नौकरी"}
    deferred = {"not right now", "not now", "no thanks", "not interested", "अभी नहीं",
                "next cohort", "i'd like the next cohort"}
    schedule_conflict = {"can't commit to the weekly schedule", "cannot commit to the weekly schedule",
                         "i can't commit to the weekly schedule", "i cannot commit to the weekly schedule"}
    pivot_commands = PIVOT_GREETINGS | deferred | schedule_conflict | {"book a pivot call", "book pivot call",
                      "send program details", "program details", "joining details", "reschedule",
                      "पिवट कॉल बुक करें", "कार्यक्रम की जानकारी भेजें", "कार्यक्रम की जानकारी",
                      "जॉइन करने की जानकारी", "समय बदलें", "जॉइन विवरण", "पिवट कॉल बुक",
                      "call me now", "please call me now", "अभी कॉल करें", "मुझे अभी कॉल करें"}
    if explicit_job and has_job:
        db.execute("UPDATE pivot_contacts SET topic = 'job' WHERE phone = ?", (phone,))
        return None
    explicit_pivot = answer in pivot_commands or bool(re.search(r"\bpivot\b|पिवट", answer))
    if has_job and contact["topic"] == "job" and not explicit_pivot and answer not in GREETINGS:
        return None
    if not db.execute("INSERT OR IGNORE INTO whatsapp_events VALUES (?)", (message_id,)).rowcount:
        return {"route": "ignore", "duplicate": True}
    if contact["opted_out_at"]:
        return {"route": "opt_out", "duplicate": False}
    received = min(occurred_at or now, now)
    if (received + timedelta(hours=24) <= now or
            (contact["last_whatsapp_at"] and timestamp(received) < contact["last_whatsapp_at"])):
        return {"route": "stale", "duplicate": False}
    db.execute("UPDATE pivot_contacts SET last_whatsapp_at = ? WHERE phone = ?", (timestamp(received), phone))
    if contact["handoff_id"] is not None:
        return {"route": "paused", "duplicate": False, "handoff_id": contact["handoff_id"]}
    booking = next((row for row in enquiries if row["booking_status"] == "confirmed" and
                    row["booking_at"] > timestamp(now)), None)
    lead = booking or enquiries[0]
    hindi = bool(re.search(r"[\u0900-\u097f]", message))
    if HANDOFF_PATTERN.search(answer) or answer == "[unsupported whatsapp message]":
        open_handoff(db, lead, "requested_or_sensitive", message, now)
        return {"route": "human", "duplicate": False}
    if has_job and not explicit_pivot and (answer in GREETINGS or contact["topic"] != "pivot"):
        db.execute("UPDATE pivot_contacts SET topic = NULL WHERE phone = ?", (phone,))
        queue(db, lead, "reply", message_id, now,
              text=("आप Pivot या Job, किसके बारे में पूछ रहे हैं?" if hindi else
                    "Is this about your Pivot enquiry or your Job enquiry? Reply Pivot or Job."))
        return {"route": "choose_topic", "duplicate": False}
    db.execute("UPDATE pivot_contacts SET topic = 'pivot' WHERE phone = ?", (phone,))
    if answer in GREETINGS | PIVOT_GREETINGS:
        options = (["Joining details", "Reschedule"] if booking else
                   ["Send program details", "Book a Pivot Call"])
        button_ids = ["pivot_join", "pivot_reschedule"] if booking else ["pivot_details", "pivot_book"]
        if hindi:
            options = (["जॉइन विवरण", "समय बदलें"] if booking else ["कार्यक्रम की जानकारी", "पिवट कॉल बुक"])
        prompt = (
            ("आपकी Pivot कॉल बुक है। आप कैसे आगे बढ़ना चाहेंगे?" if booking else
             "आप क्या चाहेंगे? कार्यक्रम की जानकारी या मुफ़्त 15 मिनट की Pivot कॉल।")
            if hindi else
            ("You have a Pivot Call booked. How can we help?" if booking else
             "Would you like Pivot program details or a free 15-minute Pivot Call?")
        )
        queue(db, lead, "reply", message_id, now, text=prompt, buttons=list(zip(button_ids, options)),
              revision=booking["booking_revision"] if booking else None)
    elif answer in {"book a pivot call", "book pivot call", "पिवट कॉल बुक करें", "पिवट कॉल बुक"}:
        link = safe_url(config["PIVOT_BOOKING_LINK"])
        if not link:
            open_handoff(db, lead, "booking_link_missing", message, now)
            return {"route": "human", "duplicate": False}
        queue(db, lead, "reply", message_id, now,
              text=("अपनी मुफ़्त 15 मिनट की Pivot कॉल बुक करें: " if hindi else
                    "Book your free 15-minute Pivot Call: ") + link)
    elif answer in {"send program details", "program details", "कार्यक्रम की जानकारी भेजें", "कार्यक्रम की जानकारी"}:
        queue(db, lead, "reply", message_id, now, text=SUMMARY[hindi], brochure=True)
    elif answer in {"call me now", "please call me now", "अभी कॉल करें", "मुझे अभी कॉल करें"}:
        if not tracked(db, lead["lead_id"])["ai_call_allowed"]:
            open_handoff(db, lead, "immediate_call_without_automated_consent", message, now)
            return {"route": "human", "duplicate": False}
        updated = db.execute("""
            UPDATE pivot_outbox SET due_at = ?, payload = json_set(payload, '$.immediate', 1)
            WHERE lead_id = ? AND action = 'voice' AND state = 'queued'
        """, (timestamp(now), lead["lead_id"])).rowcount
        if not updated:
            open_handoff(db, lead, "requested_immediate_call", message, now)
            return {"route": "human", "duplicate": False}
    elif answer in {"joining details", "reschedule", "जॉइन करने की जानकारी", "जॉइन विवरण", "समय बदलें"}:
        joining = answer in {"joining details", "जॉइन करने की जानकारी", "जॉइन विवरण"}
        link = booking["join_url" if joining else "reschedule_url"] if booking else ""
        if not link:
            open_handoff(db, lead, "booking_details_missing", message, now)
            return {"route": "human", "duplicate": False}
        label = ("Pivot कॉल से जुड़ें: " if joining else "अपनी Pivot कॉल का समय बदलें: ") if hindi else (
            "Join your Pivot Call: " if joining else "Reschedule your Pivot Call: ")
        queue(db, lead, "reply", message_id, now, text=label + link, revision=booking["booking_revision"])
    elif answer in deferred | schedule_conflict:
        update_consultant(db, lead, {"disposition": "not_now" if answer in deferred
                           else "schedule_conflict"}, message_id, now)
        if answer == "not now":
            queue(db, lead, "reply", message_id, now, text=SUMMARY[hindi], brochure=True)
    elif answer == contact["last_question"]:
        open_handoff(db, lead, "repeated_question", message, now)
        return {"route": "human", "duplicate": False}
    else:
        db.execute("UPDATE pivot_contacts SET last_question = ? WHERE phone = ?", (answer, phone))
        queue(db, lead, "ai", message_id, now, question=message, hindi=hindi)
    return {"route": "pivot", "duplicate": False}


def template_definition(config, action):
    registry = config["PIVOT_TEMPLATES"]
    spec = registry.get(action) if isinstance(registry, dict) else None
    if not isinstance(spec, dict) or spec.get("approved") is not True:
        return None
    if not re.fullmatch(r"[a-z0-9_]{1,512}", str(spec.get("name", ""))):
        return None
    if not re.fullmatch(r"[a-z]{2,3}(?:_[A-Z]{2})?", str(spec.get("language", ""))):
        return None
    if spec.get("category") not in {"MARKETING", "UTILITY"}:
        return None
    if action == "pivot_lead_intro" and spec["category"] != "MARKETING":
        return None
    if "components" in spec and not isinstance(spec["components"], list):
        return None
    return spec


def template_components(spec, lead, config):
    local = lambda value: event_time(value).astimezone(KOLKATA).strftime("%d %b %Y, %I:%M %p IST") if value else ""
    values = {
        "name": lead["name"], "booking_time": local(lead["booking_at"]), "callback_time": local(lead["callback_at"]),
        "join_url": lead["join_url"] or "", "reschedule_url": lead["reschedule_url"] or "",
        "booking_link": safe_url(config["PIVOT_BOOKING_LINK"]),
    }

    def replace(match):
        value = values.get(match[1])
        if not value:
            raise ValueError(f"Missing template field {match[1]}.")
        return value

    def render(value):
        if isinstance(value, str):
            return re.sub(r"\{\{(\w+)\}\}", replace, value)
        if isinstance(value, dict):
            return {key: render(item) for key, item in value.items()}
        if isinstance(value, list):
            return [render(item) for item in value]
        return value

    return render(spec.get("components", []))


def template_is_current(action, payload, lead, now, config):
    revision = payload.get("revision")
    if action == "pivot_lead_intro":
        return config["PIVOT_WHATSAPP_FIRST"] and lead["disposition"] == "open" and not lead["booking_id"]
    if action in {"pivot_booking_confirm", "pivot_reminder_24h", "pivot_reminder_1h", "pivot_no_show"}:
        if revision != lead["booking_revision"] or not lead["booking_at"]:
            return False
        if action == "pivot_no_show":
            return lead["booking_status"] == "no_show" and now >= event_time(lead["booking_at"]) + timedelta(minutes=15)
        if lead["booking_status"] != "confirmed" or event_time(lead["booking_at"]) <= now:
            return False
        if action == "pivot_reminder_24h":
            return now < event_time(lead["booking_at"]) - timedelta(hours=1)
        return True
    if lead["disposition"] in {"enrolled", "closed"}:
        return False
    if action == "pivot_post_call":
        return lead["disposition"] == "interested"
    if action == "pivot_next_cohort":
        return lead["disposition"] in {"not_now", "schedule_conflict"}
    if action == "pivot_early_career":
        return lead["experience_years"] is not None and lead["experience_years"] < 10
    if action == "pivot_callback_confirm":
        return revision == lead["callback_revision"] and lead["callback_at"] and event_time(lead["callback_at"]) > now
    if lead["booking_status"] in {"confirmed", "completed"} or lead["disposition"] != "open":
        return False
    if action == "pivot_missed_call":
        return revision == lead["call_revision"] and lead["call_attempt"] == 1 and lead["call_outcome"] == "unreachable"
    return revision == lead["call_revision"] and lead["final_attempt"] and lead["call_outcome"] in {"unreachable", "failed"}


def automated_channel(action):
    if action == "voice":
        return "voice"
    if action in TEMPLATES:
        return "whatsapp"
    return ""


def prepare(db, row, config, now):
    """Resolve a queued action against the current CRM state immediately before dispatch."""
    lead = tracked(db, row["lead_id"])
    action = row["action"]
    payload = json.loads(row["payload"])
    contact = db.execute("SELECT * FROM pivot_contacts WHERE phone = ?", (row["phone"],)).fetchone()
    if lead["phone"] != row["phone"]:
        return "cancelled", None, False
    if action == "voice":
        attempt = payload.get("attempt", 1)
        if (not lead["ai_call_allowed"] or attempt != lead["call_attempt"] + 1 or lead["disposition"] != "open"
                or lead["booking_id"] or contact["handoff_id"] or lead["final_attempt"]
                or (attempt > 1 and lead["call_outcome"] not in {"unreachable", "failed"})):
            return "cancelled", None, False
        if not safe_url(config["PIVOT_VOICE_URL"]):
            return "wait", None, False
        if (payload.get("after_intro") and not payload.get("immediate") and not contact["opted_out_at"]
                and config["PIVOT_WHATSAPP_PHONE_NUMBER_ID"]):
            intro = db.execute("""
                SELECT * FROM pivot_outbox WHERE lead_id = ? AND action = 'pivot_lead_intro'
            """, (lead["lead_id"],)).fetchone()
            if intro and intro["state"] == "queued" and prepare(db, intro, config, now)[0] == "ready":
                return "wait", None, False
        return "ready", {"phone": row["phone"], "crm_lead_id": lead["lead_id"],
                         "meta_lead_id": lead["meta_lead_id"], "request_id": row["dedupe_key"],
                         "attempt": attempt}, False
    if contact["opted_out_at"]:
        return "cancelled", None, False
    if action in {"reply", "ai"}:
        last_message = contact["last_whatsapp_at"]
        if contact["handoff_id"] != payload.get("handoff_id") or contact["topic"] == "job" or not last_message or (
                event_time(last_message) + timedelta(hours=24) <= now or
                (action == "ai" and reply_key(payload["question"]) != contact["last_question"])):
            return "cancelled", None, False
        if action == "ai":
            return "ready", {"question": payload["question"], "hindi": payload["hindi"]}, False
        if payload.get("revision") and (payload["revision"] != lead["booking_revision"] or
                                        lead["booking_status"] != "confirmed" or
                                        event_time(lead["booking_at"]) <= now):
            return "cancelled", None, False
        media_id = config["PIVOT_BROCHURE_MEDIA_ID"]
        media_link = safe_url(config["PIVOT_BROCHURE_URL"])
        if payload.get("brochure") and (media_id or media_link):
            return "ready", {"type": "document", "document": {
                **({"id": media_id} if media_id else {"link": media_link}),
                "filename": "Gaplytiq Pivot brochure.pdf", "caption": payload["text"],
            }}, False
        if payload.get("buttons"):
            return "ready", {"type": "interactive", "interactive": {
                "type": "button", "body": {"text": payload["text"]}, "action": {"buttons": [
                    {"type": "reply", "reply": {"id": button_id, "title": title}}
                    for button_id, title in payload["buttons"]
                ]},
            }}, False
        return "ready", {"type": "text", "text": {"body": payload["text"]}}, False
    if not lead["whatsapp_allowed"] or not template_is_current(action, payload, lead, now, config):
        return "cancelled", None, False
    if action == "pivot_missed_call" and db.execute("""
        SELECT 1 FROM pivot_outbox WHERE lead_id = ? AND action = 'voice' AND claimed_at IS NOT NULL
        AND json_extract(payload, '$.attempt') >= 2 LIMIT 1
    """, (lead["lead_id"],)).fetchone():
        return "cancelled", None, False
    if contact["handoff_id"]:
        return "wait", None, False
    spec = template_definition(config, action)
    if spec is None:
        return "wait", None, False
    try:
        components = template_components(spec, lead, config)
    except ValueError:
        return "wait", None, False
    template = {"name": spec["name"], "language": {"code": spec["language"]}}
    if components:
        template["components"] = components
    return "ready", {"type": "template", "template": template}, spec["category"] == "MARKETING"


def claim_due(db, config, now):
    if not config["PIVOT_DISPATCH_ENABLED"]:
        return {"dispatch": None}
    rows = db.execute("""
        SELECT * FROM pivot_outbox WHERE state = 'queued' AND due_at <= ?
        ORDER BY due_at, id
    """, (timestamp(now),)).fetchall()
    for row in rows:
        state, body, marketing = prepare(db, row, config, now)
        if state == "cancelled":
            db.execute("UPDATE pivot_outbox SET state = 'cancelled' WHERE id = ?", (row["id"],))
        if state != "ready":
            continue
        channel = automated_channel(row["action"])
        if channel == "whatsapp" and not config["PIVOT_WHATSAPP_PHONE_NUMBER_ID"]:
            continue
        if row["action"] == "reply" and not config["PIVOT_WHATSAPP_PHONE_NUMBER_ID"]:
            continue
        if channel and not (channel == "voice" and json.loads(row["payload"]).get("immediate")):
            cutoff = timestamp(now - timedelta(minutes=10))
            opposite = "action <> 'voice' AND action NOT IN ('ai', 'reply')" if channel == "voice" else "action = 'voice'"
            recent = db.execute(
                f"SELECT 1 FROM pivot_outbox WHERE phone = ? AND {opposite} AND COALESCE(completed_at, claimed_at) > ? LIMIT 1",
                (row["phone"], cutoff),
            ).fetchone()
            if channel == "whatsapp" and not recent:
                recent = db.execute("SELECT 1 FROM pivot_enquiries WHERE phone = ? AND call_occurred_at > ? LIMIT 1",
                                    (row["phone"], cutoff)).fetchone()
            if recent:
                continue
        if marketing:
            month_start = now.astimezone(KOLKATA).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            count = db.execute("""
                SELECT COUNT(*) FROM pivot_outbox WHERE phone = ? AND marketing = 1 AND claimed_at >= ?
            """, (row["phone"], timestamp(month_start))).fetchone()[0]
            if count >= 2:
                db.execute("UPDATE pivot_outbox SET state = 'cancelled', detail = ? WHERE id = ?",
                           ("Monthly marketing limit", row["id"]))
                continue
        db.execute("UPDATE pivot_outbox SET state = 'claimed', claimed_at = ?, marketing = ? WHERE id = ?",
                   (timestamp(now), marketing, row["id"]))
        destination = config["PIVOT_VOICE_URL"] if channel == "voice" else ""
        if row["action"] not in {"voice", "ai"}:
            destination = f"https://graph.facebook.com/v26.0/{config['PIVOT_WHATSAPP_PHONE_NUMBER_ID']}/messages"
            body = {"messaging_product": "whatsapp", "to": row["phone"].lstrip("+"), **body}
        return {"dispatch": {"id": row["id"], "action": row["action"], "url": destination, "body": body}}
    return {"dispatch": None}


def complete_dispatch(db, data, now):
    row_id = data.get("id")
    if type(row_id) is not int or not 0 < row_id < 2**63 or type(data.get("ok")) is not bool:
        raise ValueError("id and ok must be a positive integer and a Boolean.")
    row = db.execute("SELECT * FROM pivot_outbox WHERE id = ? AND state = 'claimed'", (row_id,)).fetchone()
    if row is None:
        return {"duplicate": True, "route": "ignore"}
    provider_id = require_text(data, "provider_id", 512) if data.get("provider_id") else None
    ok = data["ok"]
    if row["action"] not in {"ai", "voice"} and not provider_id:
        ok = False
    detail = data.get("detail", "")
    db.execute("""UPDATE pivot_outbox SET state = ?, provider_id = ?, completed_at = ?, detail = ?
                  WHERE id = ?""", ("completed" if ok else "failed", provider_id, timestamp(now),
                                    detail[:300] if isinstance(detail, str) else "", row_id))
    if provider_id and row["action"] not in {"ai", "voice"}:
        update_whatsapp_status(db, provider_id)
    if row["action"] == "ai":
        lead = tracked(db, row["lead_id"])
        contact = db.execute("SELECT * FROM pivot_contacts WHERE phone = ?", (row["phone"],)).fetchone()
        original = json.loads(row["payload"])
        if (lead["phone"] == row["phone"] and not contact["opted_out_at"] and not contact["handoff_id"] and
                contact["topic"] == "pivot" and contact["last_question"] == reply_key(original["question"])):
            labels = data.get("labels") if ok else None
            if (isinstance(labels, list) and 0 < len(labels) <= len(FACTS)
                    and all(isinstance(label, str) and label in FACTS for label in labels)):
                queue(db, lead, "reply", f"ai:{row_id}", now,
                      text=" ".join(FACTS[label][original["hindi"] or data.get("language") == "hi"]
                                    for label in dict.fromkeys(labels)))
            else:
                open_handoff(db, lead, "outside_approved_facts_or_ai_unavailable", original["question"], now)
    return {"route": "recorded", "duplicate": False}
