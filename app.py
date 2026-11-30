import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
from datetime import datetime, time, timedelta, timezone
from http.client import HTTPException as HTTPClientError
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from flask import (
    Flask, abort, current_app, flash, g, jsonify, redirect, render_template,
    request, session, url_for,
)
from werkzeug.exceptions import HTTPException

import pivot
from whatsapp import decide_inbound, enquiries_for_phone, migrate_lead_fields, normalize_phone


ROOT = Path(__file__).resolve().parent
KOLKATA = ZoneInfo("Asia/Kolkata")
WHATSAPP_STATUSES = ("pending", "sent", "delivered", "failed")
CALL_STATUSES = ("pending", "answered", "no_answer", "failed")
SOURCES = ("facebook", "instagram", "manual")
MAX_SQLITE_ID = 2**63 - 1
STATUS_FIELDS = (
    ("whatsapp_status", WHATSAPP_STATUSES),
    ("ai_call_status", CALL_STATUSES),
)


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def create_app(test_config=None):
    load_dotenv(ROOT / ".env")
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_mapping(
        SECRET_KEY=secrets.token_hex(32),
        DATABASE=Path(app.instance_path) / "crm.sqlite3",
        API_TOKEN=os.environ.get("CRM_API_TOKEN", "").strip(),
        PHONE_REGION=os.environ.get("CRM_PHONE_REGION", "IN").strip().upper() or "IN",
        WEBHOOK_URL=os.environ.get("N8N_WEBHOOK_URL", "").strip(),
        WEBHOOK_TOKEN=os.environ.get("N8N_WEBHOOK_TOKEN", "").strip(),
        PIVOT_AD_IDS=set(os.environ.get("PIVOT_AD_IDS", "").replace(",", " ").split()),
        PIVOT_JOB_AD_IDS=set(os.environ.get("PIVOT_JOB_AD_IDS", "").replace(",", " ").split()),
        PIVOT_WHATSAPP_FIRST=os.environ.get("PIVOT_WHATSAPP_FIRST", "").lower() == "true",
        PIVOT_ACCEPT_NEW_WHATSAPP_GREETINGS=os.environ.get("PIVOT_ACCEPT_NEW_WHATSAPP_GREETINGS", "").lower() == "true",
        PIVOT_DISPATCH_ENABLED=os.environ.get("PIVOT_DISPATCH_ENABLED", "").lower() == "true",
        PIVOT_WHATSAPP_PHONE_NUMBER_ID=os.environ.get("PIVOT_WHATSAPP_PHONE_NUMBER_ID", "").strip(),
        PIVOT_BOOKING_LINK=os.environ.get("PIVOT_BOOKING_LINK", "").strip(),
        PIVOT_BROCHURE_URL=os.environ.get("PIVOT_BROCHURE_URL", "").strip(),
        PIVOT_BROCHURE_MEDIA_ID=os.environ.get("PIVOT_BROCHURE_MEDIA_ID", "").strip(),
        PIVOT_VOICE_URL=os.environ.get("PIVOT_VOICE_URL", "").strip(),
        PIVOT_TEMPLATES=json.loads(os.environ.get("PIVOT_TEMPLATES", "").strip() or "{}"),
        PIVOT_CLOCK=lambda: datetime.now(timezone.utc),
        MAX_CONTENT_LENGTH=128 * 1024,
        TRUSTED_HOSTS=["127.0.0.1", "localhost", "[::1]"],
        SESSION_COOKIE_SAMESITE="Strict",
    )
    if test_config:
        app.config.update(test_config)
    Path(app.config["DATABASE"]).parent.mkdir(parents=True, exist_ok=True)
    app.teardown_appcontext(close_db)
    app.jinja_env.filters["local_time"] = local_time
    with app.app_context():
        db = get_db()
        db.executescript((ROOT / "schema.sql").read_text(encoding="utf-8"))
        migrate_lead_fields(db, app.config["PHONE_REGION"])
        with db:
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute("""
                SELECT l.id FROM leads l LEFT JOIN pivot_enquiries p ON l.id = p.lead_id
                WHERE p.lead_id IS NULL AND l.meta_ad_id IN (SELECT value FROM json_each(?))
            """, (json.dumps(sorted(app.config["PIVOT_AD_IDS"])),)).fetchall():
                pivot.track_intake(db, row["id"], app.config, app.config["PIVOT_CLOCK"](), schedule=False)
            db.execute(
                "INSERT OR IGNORE INTO integration_settings VALUES (1, ?, ?)",
                (app.config["WEBHOOK_URL"], app.config["WEBHOOK_TOKEN"]),
            )
    register_routes(app)
    return app


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(current_app.config["DATABASE"])
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


def close_db(error):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def utc_timestamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def now_timestamp():
    return utc_timestamp(datetime.now(timezone.utc))


def local_time(value):
    return datetime.fromisoformat(value).astimezone(KOLKATA).strftime("%d %b %Y, %I:%M %p IST")


def same_token(left, right):
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def json_object():
    payload = request.get_json()
    if not isinstance(payload, dict):
        raise ValueError("The JSON body must be an object.")
    return payload


def string_field(payload, field, limit, *, required=False):
    value = payload.get(field, "")
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"{field} must be a string of at most {limit} characters.")
    value = value.strip()
    if required and not value:
        raise ValueError(f"{field} is required.")
    if any(ord(character) < 32 or 0xD800 <= ord(character) <= 0xDFFF for character in value):
        raise ValueError(f"{field} contains an invalid character.")
    return value


def contact_fields(payload):
    name = string_field(payload, "name", 200, required=True)
    phone = string_field(payload, "phone", 60)
    email = string_field(payload, "email", 254)
    if not phone and not email:
        raise ValueError("Provide a phone number or an email address.")
    if email and not re.fullmatch(r"[^\s@]+@[^\s@]+", email):
        raise ValueError("Enter a valid email address.")
    return name, phone, email


def phone_key(value):
    return normalize_phone(value, current_app.config["PHONE_REGION"])


def whatsapp_sender(payload):
    sender = string_field(payload, "whatsapp_number", 60, required=True)
    normalized = phone_key(sender)
    if normalized is None:
        raise ValueError("whatsapp_number must be a phone number, preferably in international format.")
    return normalized


def intake_fields(payload):
    meta_id = string_field(payload, "meta_lead_id", 200, required=True)
    name, phone, email = contact_fields(payload)
    source = string_field(payload, "source", 20, required=True).lower()
    if source not in SOURCES[:2]:
        raise ValueError("source must be facebook or instagram.")
    submitted_at = string_field(payload, "submitted_at", 50, required=True)
    try:
        if "T" not in submitted_at and " " not in submitted_at:
            raise ValueError
        submitted = datetime.fromisoformat(submitted_at)
        if submitted.utcoffset() is None:
            raise ValueError
        submitted = utc_timestamp(submitted)
    except (ValueError, OverflowError):
        raise ValueError("submitted_at must be an ISO 8601 date and time with a timezone.") from None
    answers = payload.get("form_answers", {})
    if not isinstance(answers, dict):
        raise ValueError("form_answers must be a JSON object.")
    try:
        answers_json = json.dumps(answers, allow_nan=False)
    except (ValueError, RecursionError):
        raise ValueError("form_answers contains invalid JSON values.") from None
    whatsapp = payload.get("whatsapp_allowed", False)
    ai_call = payload.get("ai_call_allowed", False)
    if type(whatsapp) is not bool or type(ai_call) is not bool:
        raise ValueError("whatsapp_allowed and ai_call_allowed must be Booleans.")
    metadata = tuple(
        string_field(payload, field, limit) if field in payload else None
        for field, limit in (("meta_ad_id", 200), ("meta_form_id", 200), ("offer_label", 120))
    )
    return meta_id, name, phone, email, source, submitted, answers_json, whatsapp, ai_call, phone_key(phone), *metadata


def save_intake(db, fields, *, pivot_only=False):
    with db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT id, meta_ad_id FROM leads WHERE meta_lead_id = ?", (fields[0],)).fetchone()
        ad_id = fields[-3] if fields[-3] is not None else previous["meta_ad_id"] if previous else None
        existing_pivot = previous is not None and pivot.tracked(db, previous["id"]) is not None
        if pivot_only and not existing_pivot and ad_id not in current_app.config["PIVOT_AD_IDS"]:
            return {"route": "passthrough"}, 200
        created = db.execute(
            """
            INSERT INTO leads (
                meta_lead_id, name, phone, email, source, submitted_at,
                form_answers, whatsapp_allowed, ai_call_allowed, normalized_phone,
                meta_ad_id, meta_form_id, offer_label
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, ''), COALESCE(?, ''), COALESCE(?, ''))
            ON CONFLICT(meta_lead_id) DO NOTHING
            """, fields,
        )
        is_new = created.rowcount == 1
        if not is_new and not existing_pivot:
            db.execute(
                """
                UPDATE leads SET name = ?, phone = ?, email = ?, source = ?, submitted_at = ?,
                    form_answers = ?, whatsapp_allowed = ?, ai_call_allowed = ?, normalized_phone = ?,
                    meta_ad_id = COALESCE(?, meta_ad_id), meta_form_id = COALESCE(?, meta_form_id),
                    offer_label = COALESCE(?, offer_label)
                WHERE meta_lead_id = ?
                """,
                (*fields[1:], fields[0]),
            )
        lead_id = previous["id"] if previous else created.lastrowid
        if not existing_pivot:
            pivot.track_intake(db, lead_id, current_app.config, current_app.config["PIVOT_CLOCK"](), schedule=is_new)
    body = {"crm_lead_id": lead_id, "created": is_new}
    if pivot_only:
        body["route"] = "pivot"
    return body, 201 if is_new else 200


def get_lead(lead_id):
    lead = None
    if lead_id <= MAX_SQLITE_ID:
        lead = get_db().execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
    if lead is None:
        abort(404, "Lead not found.")
    return lead


def webhook_settings():
    return get_db().execute("SELECT * FROM integration_settings WHERE id = 1").fetchone()


def validate_webhook(url, token):
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise ValueError("Enter a valid webhook URL.") from None
    loopback = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    if url and (
        not parsed.hostname or parsed.username is not None or parsed.fragment
        or any(character.isspace() or ord(character) < 32 for character in url)
        or not url.isascii() or port == 0
        or not (parsed.scheme == "https" or (parsed.scheme == "http" and loopback))
    ):
        raise ValueError("Use an HTTPS webhook URL, or HTTP on localhost for local n8n.")
    if token and (not token.isascii() or any(ord(character) < 33 or ord(character) == 127 for character in token)):
        raise ValueError("The outbound bearer token must use printable ASCII without spaces.")


def post_followup(settings, payload):
    try:
        validate_webhook(settings["webhook_url"], settings["webhook_token"])
        headers = {"Content-Type": "application/json"}
        if settings["webhook_token"]:
            headers["Authorization"] = "Bearer " + settings["webhook_token"]
        outbound = Request(settings["webhook_url"], payload.encode("utf-8"), headers, method="POST")
        with build_opener(NoRedirects()).open(outbound, timeout=8) as response:
            return "accepted" if 200 <= response.status < 300 else "unconfirmed"
    except HTTPError as error:
        error.close()
        return "unconfirmed" if error.code >= 500 else "rejected"
    except (URLError, OSError, HTTPClientError, ValueError):
        return "unconfirmed"


def register_routes(app):
    @app.before_request
    def protect_writes():
        if request.path.startswith("/api/"):
            configured = app.config["API_TOKEN"]
            if not configured:
                return jsonify(error="CRM_API_TOKEN is not configured."), 503
            scheme, _, token = request.headers.get("Authorization", "").partition(" ")
            if scheme.lower() != "bearer" or not same_token(token, configured):
                return jsonify(error="Invalid bearer token."), 401, {"WWW-Authenticate": "Bearer"}
        elif request.method == "POST":
            expected = session.get("csrf_token")
            supplied = request.form.get("csrf_token", "")
            if not expected or not same_token(supplied, expected):
                abort(400, "This form expired. Reload the page and try again.")

    @app.context_processor
    def form_token():
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_urlsafe(32)
        return {"csrf_token": session["csrf_token"]}

    @app.errorhandler(HTTPException)
    def http_error(error):
        if request.path.startswith("/api/"):
            response = error.get_response()
            response.set_data(app.json.dumps({"error": error.description}))
            response.mimetype = "application/json"
            return response
        return error

    @app.get("/")
    def dashboard():
        today = datetime.now(KOLKATA).date()
        start = datetime.combine(today, time.min, KOLKATA)
        counts = get_db().execute(
            """
            SELECT COUNT(*) AS total,
                   COUNT(CASE WHEN submitted_at >= ? AND submitted_at < ? THEN 1 END) AS today,
                   COUNT(CASE WHEN whatsapp_status = 'delivered' THEN 1 END) AS delivered,
                   COUNT(CASE WHEN ai_call_status = 'answered' THEN 1 END) AS answered
            FROM leads
            """,
            (utc_timestamp(start), utc_timestamp(start + timedelta(days=1))),
        ).fetchone()
        return render_template("dashboard.html", counts=counts, today=today)

    @app.get("/leads")
    def leads():
        query = request.args.get("q", "").strip()[:254]
        callback = request.args.get("callback") == "1"
        conditions, parameters, selected = [], [], {}
        if query:
            pattern = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            conditions.append(r"(name LIKE ? ESCAPE '\' OR phone LIKE ? ESCAPE '\' OR email LIKE ? ESCAPE '\')")
            parameters.extend([pattern] * 3)
        for field, choices in STATUS_FIELDS:
            selected[field] = request.args.get(field, "")
            if selected[field] in choices:
                conditions.append(f"{field} = ?")
                parameters.append(selected[field])
        if callback:
            conditions.append("callback_needed = 1")
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        rows = get_db().execute(
            "SELECT * FROM leads" + where + " ORDER BY submitted_at DESC, id DESC", parameters
        ).fetchall()
        return render_template(
            "leads.html", leads=rows, query=query, callback=callback,
            status_fields=STATUS_FIELDS, selected=selected,
        )

    @app.route("/leads/new", methods=["GET", "POST"])
    def new_lead():
        if request.method == "POST":
            try:
                name, phone, email = contact_fields(request.form)
            except ValueError as error:
                flash(str(error), "error")
                return render_template("new_lead.html"), 400
            db = get_db()
            with db:
                result = db.execute(
                    """
                    INSERT INTO leads (name, phone, email, source, submitted_at, whatsapp_allowed, ai_call_allowed, normalized_phone)
                    VALUES (?, ?, ?, 'manual', ?, ?, ?, ?)
                    """,
                    (name, phone, email, now_timestamp(), request.form.get("whatsapp_allowed") == "1",
                     request.form.get("ai_call_allowed") == "1", phone_key(phone)),
                )
            flash("Lead added.")
            return redirect(url_for("lead_detail", lead_id=result.lastrowid), code=303)
        return render_template("new_lead.html")

    @app.route("/leads/<int:lead_id>", methods=["GET", "POST"])
    def lead_detail(lead_id):
        lead = get_lead(lead_id)
        db = get_db()
        if request.method == "POST":
            note = request.form.get("note", "").strip()
            if len(note) > 5000:
                abort(400, "Notes must be at most 5,000 characters.")
            with db:
                db.execute("UPDATE leads SET callback_needed = ? WHERE id = ?",
                           (request.form.get("callback_needed") == "1", lead_id))
                if note:
                    db.execute("INSERT INTO notes (lead_id, body, created_at) VALUES (?, ?, ?)",
                               (lead_id, note, now_timestamp()))
            flash("Lead updated.")
            return redirect(url_for("lead_detail", lead_id=lead_id), code=303)
        notes = db.execute("SELECT * FROM notes WHERE lead_id = ? ORDER BY id DESC", (lead_id,)).fetchall()
        latest = db.execute(
            "SELECT * FROM followup_requests WHERE lead_id = ? ORDER BY id DESC LIMIT 1", (lead_id,)
        ).fetchone()
        return render_template(
            "lead.html", lead=lead, notes=notes, answers=json.loads(lead["form_answers"]),
            related=[row for row in enquiries_for_phone(db, lead["normalized_phone"]) if row["crm_lead_id"] != lead_id],
            webhook_configured=bool(webhook_settings()["webhook_url"]), latest=latest,
            pivot_lead=pivot.tracked(db, lead_id),
            pivot_handoff=db.execute("""
                SELECT h.* FROM pivot_enquiries p JOIN pivot_contacts c ON c.phone = p.phone
                JOIN pivot_handoffs h ON c.handoff_id = h.id WHERE p.lead_id = ?
            """, (lead_id,)).fetchone(),
            request_id=latest["request_id"] if latest and latest["outcome"] != "accepted" else str(uuid4()),
        )

    @app.post("/leads/<int:lead_id>/pivot")
    def pivot_consultant(lead_id):
        get_lead(lead_id)
        db = get_db()
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                lead = pivot.tracked(db, lead_id)
                if lead is None:
                    abort(404, "Pivot enquiry not found.")
                data = {"disposition": request.form.get("disposition"),
                        "resolve_handoff": request.form.get("resolve_handoff") == "1",
                        "whatsapp_allowed": request.form.get("whatsapp_allowed") == "1",
                        "ai_call_allowed": request.form.get("ai_call_allowed") == "1"}
                experience = request.form.get("experience_years", "").strip()
                data["experience_years"] = float(experience) if experience else None
                callback_at = request.form.get("callback_at", "").strip()
                if callback_at:
                    callback_at = datetime.fromisoformat(callback_at)
                    if callback_at.tzinfo is not None:
                        raise ValueError("Enter the callback time in IST.")
                    data["callback_at"] = callback_at.replace(tzinfo=KOLKATA).isoformat()
                elif request.form.get("clear_callback") == "1":
                    data["callback_at"] = None
                pivot.update_consultant(db, lead, data, str(uuid4()), app.config["PIVOT_CLOCK"]())
            flash("Pivot enquiry updated.")
        except ValueError as error:
            flash(str(error), "error")
        return redirect(url_for("lead_detail", lead_id=lead_id), code=303)

    @app.post("/leads/<int:lead_id>/follow-up")
    def followup(lead_id):
        lead = get_lead(lead_id)
        if pivot.tracked(get_db(), lead_id):
            abort(409, "Pivot enquiries use the Pivot outreach queue.")
        settings = webhook_settings()
        if not settings["webhook_url"]:
            abort(400, "Configure the n8n webhook first.")
        request_id = request.form.get("request_id", "")
        try:
            if str(UUID(request_id, version=4)) != request_id:
                raise ValueError
        except ValueError:
            abort(400, "Invalid follow-up request ID.")
        db = get_db()
        payload = json.dumps({
            "request_id": request_id,
            "crm_lead_id": lead_id,
            "phone": lead["phone"],
            "whatsapp_allowed": bool(lead["whatsapp_allowed"]),
            "ai_call_allowed": bool(lead["ai_call_allowed"]),
        })
        with db:
            db.execute(
                """
                INSERT INTO followup_requests (lead_id, request_id, payload, attempted_at)
                VALUES (?, ?, ?, ?) ON CONFLICT(request_id) DO NOTHING
                """,
                (lead_id, request_id, payload, now_timestamp()),
            )
        saved = db.execute("SELECT * FROM followup_requests WHERE request_id = ?", (request_id,)).fetchone()
        if saved["lead_id"] != lead_id:
            abort(400, "This request ID belongs to a different lead.")
        if saved["outcome"] != "accepted":
            # Keep the idempotency key while honoring the lead's current permissions and phone.
            outgoing = json.loads(saved["payload"])
            for field in ("whatsapp_allowed", "ai_call_allowed"):
                outgoing[field] = outgoing[field] and bool(lead[field]) and outgoing["phone"] == lead["phone"]
            outcome = post_followup(settings, json.dumps(outgoing))
            with db:
                db.execute(
                    """
                    UPDATE followup_requests SET outcome = ?, attempted_at = ?
                    WHERE request_id = ? AND outcome <> 'accepted'
                    """,
                    (outcome, now_timestamp(), request_id),
                )
        return redirect(url_for("lead_detail", lead_id=lead_id), code=303)

    @app.route("/settings", methods=["GET", "POST"])
    def settings():
        saved = webhook_settings()
        url = saved["webhook_url"]
        if request.method == "POST":
            url = request.form.get("webhook_url", "").strip()
            new_token = request.form.get("webhook_token", "").strip()
            token = new_token or saved["webhook_token"]
            if request.form.get("clear_token") == "1":
                token = ""
            try:
                if len(url) > 2048 or len(token) > 2048:
                    raise ValueError("Use at most 2,048 characters per field.")
                validate_webhook(url, token)
            except ValueError as error:
                flash(str(error), "error")
                return render_template(
                    "settings.html", webhook_url=url, has_token=bool(saved["webhook_token"]),
                    api_configured=bool(app.config["API_TOKEN"]),
                ), 400
            db = get_db()
            with db:
                db.execute("UPDATE integration_settings SET webhook_url = ?, webhook_token = ? WHERE id = 1",
                           (url, token))
            flash("Integration settings saved.")
            return redirect(url_for("settings"), code=303)
        return render_template(
            "settings.html", webhook_url=url, has_token=bool(saved["webhook_token"]),
            api_configured=bool(app.config["API_TOKEN"]),
        )

    @app.post("/api/leads")
    def intake():
        try:
            fields = intake_fields(json_object())
        except (ValueError, RecursionError) as error:
            return jsonify(error=str(error) if isinstance(error, ValueError) else "JSON is too deeply nested."), 400
        body, status_code = save_intake(get_db(), fields)
        return jsonify(body), status_code

    @app.post("/api/leads/lookup")
    def lookup_enquiries():
        try:
            phone = whatsapp_sender(json_object())
        except (ValueError, RecursionError) as error:
            return jsonify(error=str(error) if isinstance(error, ValueError) else "JSON is too deeply nested."), 400
        enquiries = enquiries_for_phone(get_db(), phone)
        return jsonify(normalized_phone=phone, enquiries=[dict(row) for row in enquiries])

    @app.post("/api/whatsapp/inbound")
    def inbound_whatsapp():
        try:
            payload = json_object()
            phone = whatsapp_sender(payload)
            message_id = string_field(payload, "message_id", 512, required=True)
            message = payload.get("text")
            if not isinstance(message, str) or not message.strip() or len(message) > 4096:
                raise ValueError("text must be non-empty and at most 4,096 characters.")
        except (ValueError, RecursionError) as error:
            return jsonify(error=str(error) if isinstance(error, ValueError) else "JSON is too deeply nested."), 400
        db = get_db()
        if app.config["PIVOT_AD_IDS"]:
            with db:
                db.execute("BEGIN IMMEDIATE")
                result = pivot.inbound(db, phone, message_id, message, app.config, app.config["PIVOT_CLOCK"]())
            if result is not None:
                return jsonify(result)
        return jsonify(decide_inbound(db, phone, message_id, message))

    @app.post("/api/pivot/<operation>")
    def pivot_api(operation):
        if operation not in {"events", "dispatch", "result"}:
            abort(404)
        config = app.config
        db = get_db()
        try:
            payload = json_object()
            kind = payload.get("kind")
            now = config["PIVOT_CLOCK"]()
            if operation == "events" and kind == "lead":
                ad_id = string_field(payload, "meta_ad_id", 200)
                if ad_id not in config["PIVOT_AD_IDS"]:
                    return jsonify(route="passthrough")
                response, status_code = save_intake(db, intake_fields(payload), pivot_only=True)
                return jsonify(response), status_code
            with db:
                db.execute("BEGIN IMMEDIATE")
                if operation == "dispatch":
                    response = pivot.claim_due(db, config, now)
                elif operation == "result":
                    response = pivot.complete_dispatch(db, payload, now)
                elif not isinstance(kind, str):
                    raise ValueError("kind must be an event name.")
                elif kind in {"message", "receipt"}:
                    sender_id = config["PIVOT_WHATSAPP_PHONE_NUMBER_ID"]
                    if not sender_id or payload.get("phone_number_id") != sender_id:
                        response = {"route": "passthrough"}
                    elif kind == "receipt":
                        response = pivot.store_receipt(db, payload, now)
                    else:
                        phone = whatsapp_sender(payload)
                        message_id = string_field(payload, "message_id", 512, required=True)
                        message = pivot.require_text(payload, "text", 4096)
                        occurred_at = pivot.event_time(payload["occurred_at"]) if "occurred_at" in payload else None
                        response = pivot.inbound(db, phone, message_id, message, config, now, occurred_at)
                        if response is None:
                            response = {"route": "passthrough"}
                else:
                    response = pivot.apply_event(db, kind, payload, now)
        except (ValueError, RecursionError) as error:
            return jsonify(error=str(error) if isinstance(error, ValueError) else "JSON is too deeply nested."), 400
        return jsonify(response)

    @app.post("/api/leads/<int:lead_id>/status")
    def status(lead_id):
        if lead_id > MAX_SQLITE_ID:
            abort(404, "Lead not found.")
        try:
            payload = json_object()
            updates = {}
            for field, choices in STATUS_FIELDS:
                if field in payload:
                    if payload[field] not in choices:
                        raise ValueError(f"{field} must be one of: {', '.join(choices)}.")
                    updates[field] = payload[field]
            if not updates or len(updates) != len(payload):
                raise ValueError("Send whatsapp_status, ai_call_status, or both.")
        except (ValueError, RecursionError) as error:
            return jsonify(error=str(error) if isinstance(error, ValueError) else "JSON is too deeply nested."), 400
        assignments = ", ".join(f"{field} = ?" for field in updates)
        db = get_db()
        with db:
            result = db.execute(f"UPDATE leads SET {assignments} WHERE id = ?", (*updates.values(), lead_id))
            if result.rowcount == 0:
                abort(404, "Lead not found.")
            lead = get_lead(lead_id)
        return jsonify(crm_lead_id=lead_id, whatsapp_status=lead["whatsapp_status"], ai_call_status=lead["ai_call_status"])


if __name__ == "__main__":
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    create_app().run(host="127.0.0.1", port=5000, debug=False)
