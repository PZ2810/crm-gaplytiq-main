# Gaplytiq CRM

A single-user Flask CRM for Facebook and Instagram Instant Form leads. Lead data, notes, callback flags, the latest status for each channel, and outbound webhook settings are stored in `instance/crm.sqlite3`. The dashboard counts saved leads, including manual entries. Delivered and answered totals each count one lead per channel with that current status. Submission times and daily totals use Asia/Kolkata.

## Set up on Windows

Install Python 3.11 or later. Open PowerShell in this project folder and run:

```powershell
py -3 --version
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item -Path .env.example -Destination .env
.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(32))"
notepad .env
```

Paste the generated value after `CRM_API_TOKEN=` and save the file. This token protects requests from n8n to the CRM. The UI works with the token and webhook fields empty, so you can try manual leads right away. Keep `.env` and the `instance` folder private. Both are ignored by Git.

For each launch, run:

```powershell
.\.venv\Scripts\python.exe app.py
```

Open [http://127.0.0.1:5000](http://127.0.0.1:5000). Use **Add lead** to create a manual record. Press **Ctrl+C** in PowerShell to stop the app. Restart it after changing the inbound token. To back up your data, stop the app and copy `instance/crm.sqlite3` to a private location.

## Gaplytiq Pivot

The WhatsApp chat starts with an incoming message. Returning Pivot enquiries get a menu based on their current booking. On a shared sender, an unknown greeting passes through to the existing flow. An explicit Pivot enquiry or a legacy **Chat now** tap can start Pivot chat without a Meta lead. Set `PIVOT_ACCEPT_NEW_WHATSAPP_GREETINGS=true` only for a WhatsApp sender dedicated to Pivot if an unknown sender’s **Hi** should open the Pivot menu. Greeting, booking-link and brochure replies use the incoming WhatsApp conversation. Automated voice follow-up is a separate lead-intake action and requires automated-call consent.

### Inactive n8n drafts

- [Gaplytiq Pivot — Shared Event Intake](https://n8n.talkar.in/workflow/IkTnq7XM1m1mpFxJ) accepts events from existing workflows. It does not register a webhook.
- [Gaplytiq Pivot — Outreach Dispatcher](https://n8n.talkar.in/workflow/xnLS71BQqcxgyfkW) claims a due CRM action every 15 seconds when running. CRM dispatch defaults to disabled. The OpenAI node reuses the existing `OPENAI` credential to classify questions. The CRM renders approved English or Hindi answers from the classification, and handles anything outside the approved facts as a consultant handoff.

When preparing a future rollout, use the existing [WhatsApp Cloud API Webhook](https://n8n.talkar.in/workflow/LFuCkwY1BxD66dZg) at `https://n8n.talkar.in/webhook/whatsapp`. Pass the raw POST body to the Pivot intake sub-workflow as `{source: "whatsapp", body: ...}` before the existing parser drops the interactive button content. It emits a result per message or receipt. Keep the existing processing for `route: "passthrough"`, and avoid a second reply to messages handled by Pivot. Keep the GET verification and existing Meta registration.

In the existing [Talkar Meta lead receiver](https://n8n.talkar.in/workflow/l0ItI03sb1SOb2xu), use a Pivot ad-ID branch after **Get Lead Details from Meta**. Feed only the configured Pivot branch to the Pivot intake. Pass `{source: "meta_lead", lead: <fetched Graph lead>, event: <leadgen fields>}`, or a normalized `{kind: "lead", ...}` payload using the fields shown under **Save a lead** below. Include Meta's platform (`fb` or `ig`), submission time and the true ad ID. The sample adapter reads `whatsapp_consent` and `automated_call_consent` independently. Map the actual form keys and answers before enabling. Leave other ads on their existing branch. Previously saved leads with a configured Pivot ad ID are linked on startup without starting retroactive outreach.

### Values to configure

| Value | Where it goes |
| --- | --- |
| Pivot Meta ad ID and separate consent field names/values | `PIVOT_AD_IDS` and the Meta intake mapping. If the existing Job CRM label differs from “Job”, add its ad IDs under `PIVOT_JOB_AD_IDS`. |
| WhatsApp business phone-number ID and its Cloud API credential | `PIVOT_WHATSAPP_PHONE_NUMBER_ID` plus the **Send CRM-approved WhatsApp payload** node credential. Use the ID for the selected number, not its display number. |
| Booking provider, public booking link and webhook mapping | `PIVOT_BOOKING_LINK`. Supply a stable booking ID, CRM or Meta lead ID, confirmation and reschedule events, start time, and per-booking join and reschedule URLs. |
| Approved Pivot brochure PDF | Upload it for `PIVOT_BROCHURE_MEDIA_ID`, or set `PIVOT_BROCHURE_URL` to the approved HTTPS asset. With neither set, program details contain the short summary only. |
| Voice agent start endpoint, credential and outcome mapping | `PIVOT_VOICE_URL` and the **Request existing voice agent** node. Provide the fields for CRM correlation, attempt number, outcome, final-attempt flag and timestamp. |
| Approved templates, language, category, button payloads and variable order | Set `PIVOT_TEMPLATES` after checking the approved WhatsApp Manager versions. See the keys below. Supply `Gaplytiq-Pivot-WhatsApp-Automation(1).docx` for exact copy, timing and handoff rules. |
| Private CRM endpoint and bearer credential | Replace `https://crm.example.invalid` in the drafts with a private route to the laptop from n8n. Store `Authorization: Bearer <CRM_API_TOKEN>` in a CRM HTTP credential. |

For a remote n8n, use a private authenticated connection to the laptop or a route restricted to the n8n host. Forward only POST to `/api/pivot/events`, `/api/pivot/dispatch` and `/api/pivot/result` for these drafts, with the bearer header and the upstream Host set to `127.0.0.1`. Leave the CRM UI and Flask listener on loopback. The hosted n8n instance cannot use its own `127.0.0.1` to reach the laptop. The code adds no public access.

Approved template registry keys are `pivot_booking_confirm`, `pivot_reminder_24h`, `pivot_reminder_1h`, `pivot_missed_call`, `pivot_final_attempt`, `pivot_callback_confirm`, `pivot_no_show`, `pivot_post_call`, `pivot_next_cohort`, and `pivot_early_career`. Optionally add `pivot_lead_intro` as **MARKETING** with **Book a Pivot Call** and **Send program details**. The intro only queues when `PIVOT_WHATSAPP_FIRST=true` at intake, and only dispatches with current opt-in and approval. Legacy **Chat now** and **Not now** taps also work. **Not now** requests the brochure inside the chat and records the next-cohort disposition.

Each registry entry should provide the exact `name`, `language`, `category` (`UTILITY` or `MARKETING`), `approved: true`, and the Graph API `components` array when variables or button payloads are needed. Supported component values are `{{name}}`, `{{booking_time}}`, `{{callback_time}}`, `{{join_url}}`, `{{reschedule_url}}`, and `{{booking_link}}`. Leave missing approvals out of the registry. The two-per-contact marketing limit uses the calendar month in Asia/Kolkata. The draft uses 48 hours after the final unsuccessful call for the day-two message pending the DOCX.

### Provider and consultant events

Post to the Pivot intake from a trusted existing workflow or call `POST /api/pivot/events` through the private route. Include a stable `event_id` on booking, voice, retry and consultant events. Use `crm_lead_id` or `meta_lead_id` to correlate with the enquiry and include a time-zone offset in timestamps.

- **Booking** (`kind: "booking"`) takes `booking_id`, `status`, `occurred_at` and `starts_at` on confirmation. Statuses are `confirmed`, `rescheduled`, `cancelled`, `no_show`, and `completed`. A reschedule with a new ID can include `previous_booking_id`. Send a fresh `confirmed` event for the rebooked slot. Only the confirmed provider event queues the confirmation. No-show requires a recorded no-show and at least 15 minutes since the appointment start.
- **Voice outcome** (`kind: "voice"`) takes `attempt` (starting at 1), `outcome` (`attempted`, `unreachable`, `answered`, or `failed`), `final_attempt` (Boolean), and `occurred_at`. The voice start endpoint receives `request_id`, `crm_lead_id`, `meta_lead_id`, `phone`, and `attempt`. Pass the CRM `request_id` through as the idempotency key. If your voice workflow schedules retries, route each additional automated attempt via `kind: "voice_request"`, `attempt`, and optional `not_before` so the CRM can enforce spacing and consent. Use the provider timestamp of the actual attempt when recording outcomes.
- **Consultant** (`kind: "consultant"`) takes optional `disposition`, confirmed `experience_years`, `callback_at`, `whatsapp_allowed`, `ai_call_allowed`, and `resolve_handoff`. The Pivot section of the lead page can record these directly. STOP is stored on the contact and cannot be undone through a lead-level checkbox.

The queue claims actions once. If a provider accepts an action and its result is lost, review the provider log against the CRM claim before any manual replay. Both drafts and `PIVOT_DISPATCH_ENABLED` can stay off while testing the local mock suite:

```powershell
.\.venv\Scripts\python.exe -m unittest -v test_crm test_pivot
node n8n/test-code-nodes.cjs
```

## n8n → CRM

The remaining setup instructions describe the pre-existing generic lead and WhatsApp routes.

Use n8n to receive the Meta lead event and fetch the Instant Form data with your Meta credentials. Normalize the fields and use an [HTTP Request node](https://docs.n8n.io/integrations/builtin/core-nodes/n8n-nodes-base.httprequest/) to send a JSON POST. Store the inbound token in an n8n credential and send it as `Authorization: Bearer <CRM_API_TOKEN>`.

If you already use the CRM, stop it and back up `instance/crm.sqlite3` as above, then run `.\.venv\Scripts\python.exe -m pip install -r requirements.txt` and restart. The database upgrade preserves saved leads, notes, callback flags, and statuses and indexes existing phone numbers. Set `CRM_PHONE_REGION=IN` in `.env` before upgrading if your local numbers are Indian, or use the appropriate two-letter region for your forms. Include `+` and the country code when passing international numbers. Numbers that the CRM cannot normalize remain visible on the lead but are excluded from phone lookup.

### Save a lead

`POST http://127.0.0.1:5000/api/leads`

```json
{
  "meta_lead_id": "example-meta-001",
  "name": "Example Lead",
  "phone": "+15550100123",
  "email": "lead@example.com",
  "source": "instagram",
  "meta_ad_id": "REPLACE_AD_A_ID",
  "meta_form_id": "REPLACE_SHARED_FORM_ID",
  "offer_label": "Offer A",
  "submitted_at": "2026-11-30T10:15:00+05:30",
  "form_answers": {
    "Interest": "Product demo"
  },
  "whatsapp_allowed": true,
  "ai_call_allowed": false
}
```

Use Meta's stable lead ID as a string. Send a name and at least one contact field. Use `facebook` or `instagram` for the source, include a UTC offset or `Z` on the submission timestamp, and use an object for form answers. Map consent explicitly from your form, using JSON Booleans. Each missing permission defaults to false. Use an international phone number for outbound follow-up.

A new lead returns HTTP 201 with `{"crm_lead_id":1,"created":true}`. Repeat submissions return HTTP 200 with the same ID and `"created":false`. Send the complete normalized payload on retries. Intake refreshes the saved contact and form data and preserves notes, the callback flag, and both follow-up statuses. `meta_ad_id`, `meta_form_id`, and `offer_label` are optional strings. Omit unknown values on retries to preserve previously saved values. Each distinct Meta lead ID remains a separate enquiry even when the phone number and form ID are shared.

### Workflow 1 · Instant Form intake and ad-specific follow-up

1. In your Meta lead workflow, use the lead event and your existing Meta API credentials to retrieve the lead. Assemble the JSON shown above in **Edit Fields**. Map Meta's ad and form IDs from the event or lead data. Keep IDs as strings. Convert phones to international format and use Boolean values for permissions.
2. Add a JavaScript **Code** node named **Map Meta ad**, select **Run Once for All Items**, and paste [map-meta-ad.js](n8n/map-meta-ad.js). The Pivot ad uses the Pivot form and sends `pivot_lead_intro`. The Internship ad uses the Internship form and sends `internship_lead_intro`. When Ads Manager provides the IDs, replace `REPLACE_PIVOT_AD_ID` and `REPLACE_INTERNSHIP_AD_ID`. Confirm the approved templates use language `en` and one positional first-name parameter in the body.
3. Add an **HTTP Request** node named **Save CRM lead**, method **POST**, URL `<CRM_BASE_URL>/api/leads`, generic Header Auth with the inbound bearer credential. Enable **Send Body**, choose **JSON → Using JSON**, and use expression `={{ $json.lead }}`. Use the response body as output.
4. Add an **IF** node after the save with Boolean expression `={{ $json.created === true }}`. Stop ordinary duplicate executions here. On the true branch, add a second **IF** with Boolean expression `={{ !!$('Map Meta ad').item.json.whatsapp_payload }}`. Connect the true branch directly to the WhatsApp Cloud API send step. Use JSON body `={{ $('Map Meta ad').item.json.whatsapp_payload }}`. The false branch skips WhatsApp. For this immediate Pivot route, keep CRM WhatsApp-first intro queueing and the chat flow's delayed Pivot intro off for these submissions.
5. Continue both branches to your existing AI call permission check. Use `={{ $('Map Meta ad').item.json.lead.ai_call_allowed === true && /^\+[1-9][0-9]{1,14}$/.test($('Map Meta ad').item.json.lead.phone) }}`. On the WhatsApp branch, put the call check after the send attempt. Keep the ID from **Save CRM lead** with the provider's message and call IDs so callbacks can update the correct CRM record. Preserve your existing failure paths and status callbacks. If you later map an ad that was previously skipped, use an explicit replay workflow only for enquiries that you verify have no previous send. Keep durable per-channel send state if you automate such replays.

### Update a follow-up outcome

`POST http://127.0.0.1:5000/api/leads/1/status` uses the returned CRM lead ID and the same bearer credential.

```json
{
  "whatsapp_status": "delivered",
  "ai_call_status": "answered"
}
```

Send either status field or both. WhatsApp accepts `pending`, `sent`, `delivered`, and `failed`. Use `sent` when the provider confirms sending and `delivered` when its delivery receipt arrives. AI calls accept `pending`, `answered`, `no_answer`, and `failed`. The CRM saves the latest update it receives for each included field. Have n8n deduplicate provider events and guard against late events overwriting a newer outcome.

### Lookup enquiries by WhatsApp number

`POST <CRM_BASE_URL>/api/leads/lookup` with the same bearer credential and a JSON body.

```json
{"whatsapp_number": "+12025550123"}
```

Example response:

```json
{
  "normalized_phone": "+12025550123",
  "enquiries": [
    {"crm_lead_id": 2, "meta_ad_id": "AD_B", "meta_form_id": "SHARED_FORM", "offer_label": "Offer B", "submitted_at": "2026-11-30T05:00:00.000000+00:00"},
    {"crm_lead_id": 1, "meta_ad_id": "AD_A", "meta_form_id": "SHARED_FORM", "offer_label": "Offer A", "submitted_at": "2026-11-29T05:00:00.000000+00:00"}
  ]
}
```

`enquiries` is empty for an unfamiliar number. Formatting differences are normalized. If you pass Meta's digits-only sender ID, prefix it with `+` so it is interpreted as international.

### Workflow 2 · Returning WhatsApp messages

1. Create a separate workflow using [WhatsApp Trigger](https://docs.n8n.io/integrations/builtin/trigger-nodes/n8n-nodes-base.whatsapptrigger/) with event **Messages** and your WhatsApp OAuth credential. If your Meta app already has a WhatsApp webhook, route its incoming events to this workflow from the existing receiver. A Meta app has one registered WhatsApp callback URL. Keep delivery receipts on your existing status-update branch.
2. Add a JavaScript **Code** node named **Extract WhatsApp text**, select **Run Once for All Items**, and paste [extract-whatsapp-text.js](n8n/extract-whatsapp-text.js). It emits real inbound text messages and discards status-only events and media. If your Meta app serves multiple business numbers, filter on the emitted `phone_number_id` for this CRM's configured sender before continuing.
3. Add an **HTTP Request** node named **Route inbound**, method **POST**, URL `<CRM_BASE_URL>/api/whatsapp/inbound`, and the same Header Auth credential. Select **JSON → Using JSON** for the body and set the expression to `={{ { whatsapp_number: $json.whatsapp_number, message_id: $json.message_id, text: $json.text } }}`. This endpoint performs the phone lookup, records the message ID, and updates offer choice state in one transaction. A standalone lookup call is optional.
4. After **Route inbound**, add an **IF** with expression `={{ $json.duplicate === false }}`. Leave the false output disconnected. Add a **Switch** on `={{ $json.route }}` for `reply`, `offer`, and `human`. For `reply`, use [WhatsApp Business Cloud](https://docs.n8n.io/integrations/builtin/app-nodes/n8n-nodes-base.whatsapp/) **Message → Send**, select your business sender, set recipient to `={{ $('Extract WhatsApp text').item.json.whatsapp_number }}`, and set the text body to `={{ $('Route inbound').item.json.reply_text }}`.
5. For `offer`, use a **Switch** on `={{ $json.offer_label }}` with one branch per configured offer. Pass `crm_lead_ids` to the matching inbound offer flow, and use the returned reply text as the default response if that flow has no own response. For `human`, connect an action that creates a task or forwards the message to your support inbox. Pass the sender and original text from **Extract WhatsApp text**. If `reply_text` is present, send it as the acknowledgement after handing off. Keep the original ad and AI call workflow disconnected from these branches.

Example inbound request:

```json
{"whatsapp_number": "+12025550123", "message_id": "wamid.example", "text": "Hi"}
```

A greeting for one labelled offer asks whether the sender is following up on it. Multiple distinct labels are listed as choices. With zero labelled offers, the reply is “Hi! How can we help you today?” An offer name match ignores case and extra spaces. With one offer, “yes” also selects it. Choices expire after 24 hours. “HUMAN” or “something else” routes to a person, and unclear choices prompt for clarification.

An accepted decision claims the inbound message ID permanently. A retry returns `{"duplicate":true,"route":"ignore"}` and has no send or handoff actions. Keep **Retry On Fail** disabled on the WhatsApp send node to avoid repeating a send with an ambiguous outcome. If a workflow stops after claiming the event, review that failure in n8n before sending a reply manually.

## CRM → n8n

1. Create a POST [Webhook node](https://docs.n8n.io/integrations/builtin/core-nodes/n8n-nodes-base.webhook/) in n8n. Configure **Header Auth** with header name `Authorization` and value `Bearer <a separate random outbound token>`. Publish the workflow and copy its production webhook URL.
2. In the CRM, open **Integration settings**, paste that URL and the outbound token, and save. This enables **Request follow-up** on each lead. HTTPS works for remote webhooks, and HTTP is supported for loopback development. You can also seed these settings through `N8N_WEBHOOK_URL` and `N8N_WEBHOOK_TOKEN` in `.env` before the database is first created. Subsequent changes use the settings screen.
3. Read the webhook body in n8n, usually under `$json.body`. Use `request_id` as a durable deduplication key. Check the phone and each channel's permission, use WhatsApp before the AI call when both are permitted, and post outcomes back to the CRM with `crm_lead_id`. Return a 2xx response promptly after accepting the request, before waiting on provider outcomes. A duplicate request already accepted by n8n should also receive a 2xx response.

```json
{
  "request_id": "a11d8b31-77df-4f56-a8b9-d344806dab00",
  "crm_lead_id": 1,
  "phone": "+15550100123",
  "whatsapp_allowed": true,
  "ai_call_allowed": false
}
```

The lead page shows webhook acceptance separately from the two channel statuses. If acceptance is unconfirmed or rejected, retrying from the lead page uses the same request ID. After acceptance, a fresh click from the refreshed lead page creates a new follow-up request.

## Optional connectivity for remote n8n

A remotely hosted n8n instance cannot reach your laptop's `127.0.0.1`. A locally installed n8n process on the same Windows host can use the loopback URLs. If n8n runs in a container or on a hosted service, configure a secure route to the laptop using an authenticated private connection or a TLS reverse proxy through a secure tunnel. Set `CRM_BASE_URL` in the n8n instructions to that route's base URL (or `http://127.0.0.1:5000` when n8n runs on the laptop). Allow only POSTs to `/api/leads`, `/api/leads/<numeric-id>/status`, `/api/leads/lookup`, and `/api/whatsapp/inbound`. Forward the Authorization header and use `127.0.0.1:5000` as the upstream host. Keep the UI and the Flask listener local. The laptop and CRM must be running when n8n posts to them.

The outbound CRM-to-n8n request can use your hosted n8n webhook's HTTPS URL directly. Returning outcomes to the CRM still requires the inbound route.

## Run the local smoke test

```powershell
.\.venv\Scripts\python.exe -m unittest -v test_crm
```

The tests use fake leads and WhatsApp events, temporary SQLite databases, and a loopback mock webhook. If you already have Node.js, also run `node n8n/test-code-nodes.cjs` to test both Code node snippets with fixtures. Neither test command contacts WhatsApp or the AI calling service.
