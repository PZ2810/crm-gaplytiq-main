CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY,
    meta_lead_id TEXT UNIQUE,
    name TEXT NOT NULL,
    phone TEXT NOT NULL,
    email TEXT NOT NULL,
    source TEXT NOT NULL,
    submitted_at TEXT NOT NULL,
    form_answers TEXT NOT NULL DEFAULT '{}',
    whatsapp_allowed INTEGER NOT NULL DEFAULT 0,
    ai_call_allowed INTEGER NOT NULL DEFAULT 0,
    whatsapp_status TEXT NOT NULL DEFAULT 'pending',
    ai_call_status TEXT NOT NULL DEFAULT 'pending',
    callback_needed INTEGER NOT NULL DEFAULT 0,
    meta_ad_id TEXT NOT NULL DEFAULT '',
    meta_form_id TEXT NOT NULL DEFAULT '',
    offer_label TEXT NOT NULL DEFAULT '',
    normalized_phone TEXT
);

CREATE INDEX IF NOT EXISTS leads_submitted_at ON leads (submitted_at);

CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY,
    lead_id INTEGER NOT NULL REFERENCES leads(id),
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS notes_lead_id ON notes (lead_id);

CREATE TABLE IF NOT EXISTS integration_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    webhook_url TEXT NOT NULL,
    webhook_token TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS followup_requests (
    id INTEGER PRIMARY KEY,
    lead_id INTEGER NOT NULL REFERENCES leads(id),
    request_id TEXT NOT NULL UNIQUE,
    payload TEXT NOT NULL,
    outcome TEXT NOT NULL DEFAULT 'pending',
    attempted_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS followup_requests_lead_id ON followup_requests (lead_id);

CREATE TABLE IF NOT EXISTS whatsapp_events (
    message_id TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS whatsapp_choices (
    normalized_phone TEXT PRIMARY KEY,
    options TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pivot_contacts (
    phone TEXT PRIMARY KEY,
    opted_out_at TEXT,
    last_whatsapp_at TEXT,
    topic TEXT,
    last_question TEXT,
    handoff_id INTEGER
);

CREATE TABLE IF NOT EXISTS pivot_enquiries (
    lead_id INTEGER PRIMARY KEY REFERENCES leads(id),
    phone TEXT REFERENCES pivot_contacts(phone),
    disposition TEXT NOT NULL DEFAULT 'open',
    experience_years REAL,
    call_attempt INTEGER NOT NULL DEFAULT 0,
    call_outcome TEXT,
    call_revision TEXT,
    call_occurred_at TEXT,
    final_attempt INTEGER NOT NULL DEFAULT 0,
    callback_at TEXT,
    callback_revision TEXT,
    booking_id TEXT,
    booking_status TEXT,
    booking_at TEXT,
    booking_revision TEXT,
    booking_updated_at TEXT,
    join_url TEXT,
    reschedule_url TEXT
);

CREATE INDEX IF NOT EXISTS pivot_enquiries_phone ON pivot_enquiries (phone);

CREATE TABLE IF NOT EXISTS pivot_events (
    kind TEXT NOT NULL,
    event_id TEXT NOT NULL,
    received_at TEXT NOT NULL,
    PRIMARY KEY (kind, event_id)
);

CREATE TABLE IF NOT EXISTS pivot_receipts (
    message_id TEXT NOT NULL,
    status TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    PRIMARY KEY (message_id, status, occurred_at)
);

CREATE TABLE IF NOT EXISTS pivot_handoffs (
    id INTEGER PRIMARY KEY,
    phone TEXT NOT NULL REFERENCES pivot_contacts(phone),
    lead_id INTEGER NOT NULL REFERENCES leads(id),
    reason TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS pivot_outbox (
    id INTEGER PRIMARY KEY,
    dedupe_key TEXT NOT NULL UNIQUE,
    lead_id INTEGER NOT NULL REFERENCES leads(id),
    phone TEXT NOT NULL REFERENCES pivot_contacts(phone),
    action TEXT NOT NULL,
    payload TEXT NOT NULL,
    due_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued',
    claimed_at TEXT,
    marketing INTEGER NOT NULL DEFAULT 0,
    provider_id TEXT,
    completed_at TEXT,
    detail TEXT
);

CREATE INDEX IF NOT EXISTS pivot_outbox_due ON pivot_outbox (state, due_at);
CREATE INDEX IF NOT EXISTS pivot_outbox_contact ON pivot_outbox (phone, claimed_at);
CREATE INDEX IF NOT EXISTS pivot_outbox_provider ON pivot_outbox (provider_id);
