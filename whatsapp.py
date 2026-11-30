import json
import re
from datetime import datetime, timedelta, timezone

import phonenumbers


def normalize_phone(phone, region):
    if not phone or not re.fullmatch(r"[+0-9 ().-]{1,60}", phone):
        return None
    digits = re.sub(r"[^0-9]", "", phone)
    candidates = [phone]
    if not phone.startswith("+") and digits:
        candidates.append("+" + digits)
    for candidate in candidates:
        try:
            number = phonenumbers.parse(candidate, region)
        except phonenumbers.NumberParseException:
            continue
        if phonenumbers.is_possible_number(number):
            return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)
    return None


def migrate_lead_fields(db, region):
    with db:
        db.execute("BEGIN IMMEDIATE")
        columns = {column["name"] for column in db.execute("PRAGMA table_info(leads)")}
        if "meta_ad_id" not in columns:
            db.execute("ALTER TABLE leads ADD COLUMN meta_ad_id TEXT NOT NULL DEFAULT ''")
        if "meta_form_id" not in columns:
            db.execute("ALTER TABLE leads ADD COLUMN meta_form_id TEXT NOT NULL DEFAULT ''")
        if "offer_label" not in columns:
            db.execute("ALTER TABLE leads ADD COLUMN offer_label TEXT NOT NULL DEFAULT ''")
        if "normalized_phone" not in columns:
            db.execute("ALTER TABLE leads ADD COLUMN normalized_phone TEXT")
            leads = db.execute("SELECT id, phone FROM leads WHERE phone <> ''").fetchall()
            db.executemany(
                "UPDATE leads SET normalized_phone = ? WHERE id = ?",
                ((normalize_phone(lead["phone"], region), lead["id"]) for lead in leads),
            )
        db.execute("CREATE INDEX IF NOT EXISTS leads_normalized_phone ON leads (normalized_phone)")


def enquiries_for_phone(db, phone):
    if phone is None:
        return []
    return db.execute(
        """
        SELECT id AS crm_lead_id, meta_ad_id, meta_form_id, offer_label, submitted_at
        FROM leads
        WHERE normalized_phone = ?
        ORDER BY submitted_at DESC, id DESC
        """,
        (phone,),
    ).fetchall()


def reply_key(text):
    return " ".join(text.casefold().split()).strip("!?. ,")


def offer_options(enquiries):
    offers = {}
    for enquiry in enquiries:
        label = enquiry["offer_label"]
        key = reply_key(label)
        if key:
            option = offers.setdefault(key, {"offer_label": label, "crm_lead_ids": []})
            option["crm_lead_ids"].append(enquiry["crm_lead_id"])
    return list(offers.values())


def choice_prompt(options):
    if len(options) == 1:
        return f"Hi! Are you following up on your enquiry about {options[0]['offer_label']}?"
    labels = ", ".join(option["offer_label"] for option in options)
    return f"Hi! Is this about {labels}, or something else?"


def decide_inbound(db, phone, message_id, message):
    with db:
        claimed = db.execute(
            "INSERT INTO whatsapp_events (message_id) VALUES (?) ON CONFLICT DO NOTHING",
            (message_id,),
        )
        if claimed.rowcount == 0:
            return {"duplicate": True, "route": "ignore"}
        return route_message(db, phone, message)


def route_message(db, phone, message):
    answer = reply_key(message)
    now = datetime.now(timezone.utc)
    db.execute("DELETE FROM whatsapp_choices WHERE expires_at <= ?", (now.isoformat(),))
    if answer in {"human", "agent", "person", "talk to a human", "something else", "other", "no"}:
        db.execute("DELETE FROM whatsapp_choices WHERE normalized_phone = ?", (phone,))
        return {"duplicate": False, "route": "human", "reply_text": "I'll pass your message to a person."}

    if answer in {"hi", "hello", "hey", "hiya", "namaste"}:
        options = offer_options(enquiries_for_phone(db, phone))
        if not options:
            db.execute("DELETE FROM whatsapp_choices WHERE normalized_phone = ?", (phone,))
            return {"duplicate": False, "route": "reply", "reply_text": "Hi! How can we help you today?"}
        db.execute(
            """
            INSERT INTO whatsapp_choices (normalized_phone, options, expires_at) VALUES (?, ?, ?)
            ON CONFLICT(normalized_phone) DO UPDATE SET options = excluded.options, expires_at = excluded.expires_at
            """,
            (phone, json.dumps(options), (now + timedelta(hours=24)).isoformat()),
        )
        return {
            "duplicate": False, "route": "reply",
            "reply_text": choice_prompt(options) + "\nReply with the offer name or HUMAN to speak to someone.",
        }

    pending = db.execute(
        "SELECT options FROM whatsapp_choices WHERE normalized_phone = ?", (phone,)
    ).fetchone()
    if pending is None:
        return {"duplicate": False, "route": "human"}
    options = json.loads(pending["options"])
    choice = next((option for option in options if reply_key(option["offer_label"]) == answer), None)
    if choice is None and len(options) == 1 and answer in {"yes", "y", "yep"}:
        choice = options[0]
    if choice is None:
        return {
            "duplicate": False, "route": "reply",
            "reply_text": "Which enquiry did you mean? Reply with one of these offer names: "
            + ", ".join(option["offer_label"] for option in options)
            + ". Reply HUMAN to speak to someone.",
        }
    db.execute("DELETE FROM whatsapp_choices WHERE normalized_phone = ?", (phone,))
    return {
        "duplicate": False, "route": "offer", **choice,
        "reply_text": f"Thanks! How can we help with {choice['offer_label']}?",
    }
