// Code node, Run Once for All Items.
// Input: a CRM event, { source: "whatsapp", body: <Meta envelope> },
// or { source: "meta_lead", lead: <fetched lead>, event: <leadgen value> }.
const consent = (value) => value === true || (typeof value === "string" &&
  ["yes", "true", "agree", "i agree", "i consent", "opt in"].includes(value.trim().toLowerCase()));
const iso = (value) => {
  if (value === null || value === undefined || value === "") return undefined;
  const date = /^\d{1,12}$/.test(String(value))
    ? new Date(Number(value) * 1000) : new Date(value);
  return Number.isFinite(date.valueOf()) ? date.toISOString() : undefined;
};
const buttonLabels = {
  pivot_join: "Joining details",
  pivot_reschedule: "Reschedule",
  pivot_details: "Send program details",
  pivot_book: "Book a Pivot Call",
};

function whatsapp(input) {
  const envelope = input.body ?? input;
  const values = Array.isArray(envelope.entry)
    ? envelope.entry.flatMap((entry) => (entry.changes ?? [])
        .filter((change) => change.field === "messages").map((change) => change.value))
    : [envelope.value ?? envelope];
  const events = [];
  for (const value of values) {
    const phone_number_id = String(value?.metadata?.phone_number_id ?? "");
    if (!phone_number_id) continue;
    for (const message of value.messages ?? []) {
      if (!message.id || !/^\+?[1-9][0-9]{1,14}$/.test(message.from ?? "")) continue;
      const interactive = message.interactive?.button_reply ?? message.interactive?.list_reply;
      const text = message.text?.body ?? message.button?.text ?? interactive?.title
        ?? buttonLabels[interactive?.id] ?? "[Unsupported WhatsApp message]";
      if (typeof text !== "string" || !text.trim()) continue;
      events.push({ kind: "message", phone_number_id, message_id: String(message.id),
        whatsapp_number: "+" + message.from.replace(/^\+/, ""), text, occurred_at: iso(message.timestamp) });
    }
    for (const receipt of value.statuses ?? []) {
      const occurred_at = iso(receipt.timestamp);
      if (receipt.id && occurred_at && ["sent", "delivered", "read", "failed"].includes(receipt.status)) {
        events.push({ kind: "receipt", phone_number_id, message_id: String(receipt.id),
          status: receipt.status, occurred_at });
      }
    }
  }
  return events;
}

function lead(input) {
  const graph = input.lead ?? {};
  const event = input.event ?? {};
  const fields = Object.fromEntries((graph.field_data ?? [])
    .filter((entry) => typeof entry.name === "string" && Array.isArray(entry.values))
    .map((entry) => [entry.name.toLowerCase(), entry.values.length === 1 ? entry.values[0] : entry.values]));
  const platform = String(graph.platform ?? event.platform ?? input.platform ?? "").toLowerCase();
  const meta_lead_id = String(graph.id ?? event.leadgen_id ?? "");
  const meta_ad_id = String(graph.ad_id ?? event.ad_id ?? "");
  const submitted_at = iso(graph.created_time ?? event.created_time);
  const source = { fb: "facebook", facebook: "facebook", ig: "instagram", instagram: "instagram" }[platform];
  if (!meta_lead_id || !meta_ad_id || !submitted_at || !source) return [];
  return [{
    kind: "lead", meta_lead_id, meta_ad_id, submitted_at, source,
    meta_form_id: String(graph.form_id ?? event.form_id ?? ""),
    name: String(fields.full_name ?? fields.name ?? "Meta enquiry"),
    phone: String(fields.phone_number ?? fields.phone ?? fields.mobile_number ?? ""),
    email: String(fields.email ?? ""),
    form_answers: fields,
    whatsapp_allowed: consent(fields.whatsapp_consent),
    ai_call_allowed: consent(fields.automated_call_consent),
  }];
}

return $input.all().flatMap((item, index) => {
  const input = item.json;
  let events;
  if (input.source === "meta_lead") {
    events = lead(input);
  } else if (input.source === "whatsapp" || Array.isArray((input.body ?? input).entry)) {
    events = whatsapp(input);
  } else {
    const body = input.body ?? input;
    events = ["lead", "booking", "voice", "voice_request", "consultant", "message", "receipt"].includes(body.kind) ? [body] : [];
  }
  return events.map((event) => ({ json: event, pairedItem: { item: index } }));
});
