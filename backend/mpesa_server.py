"""Production-ready FastAPI + Safaricom Daraja 3.0 M-Pesa STK Push backend for CoastBook KE.

Includes:
- Safaricom Daraja 3.0 STK Push initiation & idempotent callback handling
- Automatic server-side WhatsApp receipt dispatch on payment confirmation
  (supports Dial API `https://getdial.ai` or Meta WhatsApp Cloud API, with safe dry-run fallback)
- Delivery & read-receipt webhook tracking (`SENT` -> `DELIVERED` -> `READ`)
- Day-before arrival reminder trigger (auto-calls unconfirmed guests via Dial voice or sends follow-up)
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import logging
import os
import sqlite3
from pathlib import Path
from typing import Any
from urllib import request

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

logger = logging.getLogger("coastbook")
logging.basicConfig(level=logging.INFO)

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.getenv("COASTBOOK_DB_PATH", str(ROOT / "coastbook.sqlite")))

# Property branding
PROPERTY_NAME = os.getenv("COASTBOOK_PROPERTY_NAME", "CoastBook KE")
OWNER_WHATSAPP = os.getenv("COASTBOOK_OWNER_WHATSAPP", "")

# Safaricom Daraja 3.0 configuration
DARAJA_ENV = os.getenv("DARAJA_ENV", "sandbox")  # "sandbox" or "production"
DARAJA_BASE = (
    "https://api.safaricom.co.ke"
    if DARAJA_ENV == "production"
    else "https://sandbox.safaricom.co.ke"
)
CONSUMER_KEY = os.getenv("DARAJA_CONSUMER_KEY", "")
CONSUMER_SECRET = os.getenv("DARAJA_CONSUMER_SECRET", "")
SHORTCODE = os.getenv("DARAJA_SHORTCODE", "174379")
PASSKEY = os.getenv("DARAJA_PASSKEY", "")
CALLBACK_URL = os.getenv("DARAJA_CALLBACK_URL", "https://example.com/api/mpesa/callback")
WEBHOOK_SECRET = os.getenv("COASTBOOK_WEBHOOK_SECRET", "")

# Messaging / Voice provider configuration (Dial primary, Meta WhatsApp Cloud fallback)
DIAL_API_KEY = os.getenv("DIAL_API_KEY", "")
DIAL_API_BASE = os.getenv("DIAL_API_BASE", "https://api.getdial.ai/v1").rstrip("/")
DIAL_FROM_NUMBER = os.getenv("DIAL_FROM_NUMBER", "")

WA_CLOUD_TOKEN = os.getenv("WA_CLOUD_TOKEN", "")
WA_PHONE_NUMBER_ID = os.getenv("WA_PHONE_NUMBER_ID", "")

app = FastAPI(title="CoastBook KE — Direct Booking, M-Pesa & WhatsApp API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("ALLOWED_ORIGINS", "*").split(","),
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Webhook-Secret"],
)

assets_dir = ROOT / "assets"
if assets_dir.exists():
    app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bookings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ref TEXT UNIQUE NOT NULL,
                guest_name TEXT NOT NULL,
                phone TEXT NOT NULL,
                item_name TEXT NOT NULL,
                check_in_date TEXT NOT NULL DEFAULT '',
                details TEXT NOT NULL,
                amount_kes INTEGER NOT NULL,
                checkout_request_id TEXT,
                mpesa_receipt TEXT,
                status TEXT NOT NULL DEFAULT 'PENDING',
                wa_status TEXT NOT NULL DEFAULT 'NOT_SENT',
                wa_message_id TEXT,
                arrival_confirmed INTEGER NOT NULL DEFAULT 0,
                reminder_status TEXT NOT NULL DEFAULT 'NONE',
                created_at TEXT NOT NULL
            )
            """
        )
        # Safe lightweight migration for older databases
        existing_cols = {r["name"] for r in conn.execute("PRAGMA table_info(bookings)").fetchall()}
        migrations = {
            "check_in_date": "TEXT NOT NULL DEFAULT ''",
            "wa_status": "TEXT NOT NULL DEFAULT 'NOT_SENT'",
            "wa_message_id": "TEXT",
            "arrival_confirmed": "INTEGER NOT NULL DEFAULT 0",
            "reminder_status": "TEXT NOT NULL DEFAULT 'NONE'",
        }
        for col, ddl in migrations.items():
            if col not in existing_cols:
                conn.execute(f"ALTER TABLE bookings ADD COLUMN {col} {ddl}")


init_db()


class StkRequest(BaseModel):
    ref: str = Field(..., min_length=3, max_length=24)
    guest_name: str = Field(..., min_length=2, max_length=120)
    phone: str = Field(..., pattern=r"^254[17]\d{8}$")
    item_name: str = Field(..., min_length=2, max_length=160)
    check_in_date: str = Field(default="", pattern=r"^(\d{4}-\d{2}-\d{2})?$")
    details: str = Field(..., min_length=2, max_length=240)
    amount_kes: int = Field(..., ge=1)


class WhatsAppStatusWebhook(BaseModel):
    message_id: str
    status: str  # SENT, DELIVERED, READ, FAILED
    reply_text: str | None = None


def _http_post_json(url: str, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    req = request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    with request.urlopen(req, timeout=15) as resp:
        raw = resp.read().decode("utf-8", "ignore")
        return json.loads(raw) if raw.strip() else {"ok": True}


def format_confirmation_message(booking: dict[str, Any]) -> str:
    return (
        f"Hi {booking['guest_name']}, your booking ({booking['ref']}) at {PROPERTY_NAME} is CONFIRMED! "
        f"{booking['item_name']} ({booking['details']}). "
        f"M-Pesa Receipt: {booking['mpesa_receipt']} (KES {int(booking['amount_kes']):,}). "
        f"Reply with your estimated arrival time so our team is ready to welcome you."
    )


def send_whatsapp_message(to_phone: str, text: str) -> dict[str, Any]:
    """Dispatches a server-side WhatsApp message via Dial (primary) or Meta Cloud API."""
    e164 = f"+{to_phone.lstrip('+')}"

    if DIAL_API_KEY and DIAL_FROM_NUMBER:
        res = _http_post_json(
            f"{DIAL_API_BASE}/whatsapp/messages",
            {
                "from": DIAL_FROM_NUMBER,
                "to": e164,
                "body": text,
                "track_receipts": True,
            },
            {"Authorization": f"Bearer {DIAL_API_KEY}"},
        )
        return {
            "provider": "dial",
            "status": "SENT",
            "message_id": str(res.get("id") or res.get("message_id") or ""),
        }

    if WA_CLOUD_TOKEN and WA_PHONE_NUMBER_ID:
        res = _http_post_json(
            f"https://graph.facebook.com/v21.0/{WA_PHONE_NUMBER_ID}/messages",
            {
                "messaging_product": "whatsapp",
                "to": to_phone.lstrip("+"),
                "type": "text",
                "text": {"body": text},
            },
            {"Authorization": f"Bearer {WA_CLOUD_TOKEN}"},
        )
        msg_id = ""
        msgs = res.get("messages") or []
        if msgs and isinstance(msgs[0], dict):
            msg_id = str(msgs[0].get("id", ""))
        return {"provider": "meta_cloud", "status": "SENT", "message_id": msg_id}

    logger.info("[DRY-RUN WHATSAPP] to=%s body=%s", e164, text)
    return {
        "provider": "dry_run",
        "status": "QUEUED_DRY_RUN",
        "message_id": f"dry_{to_phone}_{int(dt.datetime.now(dt.timezone.utc).timestamp())}",
    }


def trigger_arrival_voice_call(booking: dict[str, Any]) -> dict[str, Any]:
    """Places an automated day-before arrival confirmation call via Dial when WhatsApp wasn't confirmed."""
    e164 = f"+{booking['phone'].lstrip('+')}"
    script = (
        f"Hello {booking['guest_name']}, this is {PROPERTY_NAME} calling to confirm your arrival time "
        f"tomorrow for booking {booking['ref']} ({booking['item_name']}). "
        f"Please let us know when you expect to arrive so we can prepare your welcome."
    )
    if DIAL_API_KEY and DIAL_FROM_NUMBER:
        res = _http_post_json(
            f"{DIAL_API_BASE}/calls",
            {
                "from": DIAL_FROM_NUMBER,
                "to": e164,
                "message": script,
                "metadata": {"booking_ref": booking["ref"]},
            },
            {"Authorization": f"Bearer {DIAL_API_KEY}"},
        )
        return {
            "provider": "dial_voice",
            "status": "CALL_INITIATED",
            "call_id": str(res.get("id") or res.get("call_id") or ""),
        }

    logger.info("[DRY-RUN VOICE CALL] to=%s ref=%s", e164, booking["ref"])
    return {"provider": "dry_run", "status": "CALL_DRY_RUN", "call_id": f"call_dry_{booking['ref']}"}


def get_daraja_token() -> str:
    if not CONSUMER_KEY or not CONSUMER_SECRET:
        raise HTTPException(status_code=503, detail="Daraja credentials not configured")
    creds = base64.b64encode(f"{CONSUMER_KEY}:{CONSUMER_SECRET}".encode()).decode()
    req = request.Request(
        f"{DARAJA_BASE}/oauth/v1/generate?grant_type=client_credentials",
        headers={"Authorization": f"Basic {creds}"},
    )
    with request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode())["access_token"]


@app.get("/")
def serve_frontend() -> FileResponse:
    return FileResponse(ROOT / "index.html")


@app.post("/api/mpesa/stkpush")
def trigger_stk_push(payload: StkRequest) -> dict[str, Any]:
    token = get_daraja_token()
    timestamp = dt.datetime.now(dt.timezone(dt.timedelta(hours=3))).strftime("%Y%m%d%H%M%S")
    password = base64.b64encode(f"{SHORTCODE}{PASSKEY}{timestamp}".encode()).decode()

    body = {
        "BusinessShortCode": SHORTCODE,
        "Password": password,
        "Timestamp": timestamp,
        "TransactionType": "CustomerPayBillOnline",
        "Amount": payload.amount_kes,
        "PartyA": payload.phone,
        "PartyB": SHORTCODE,
        "PhoneNumber": payload.phone,
        "CallBackURL": CALLBACK_URL,
        "AccountReference": payload.ref[:12],
        "TransactionDesc": f"Booking {payload.ref}",
    }
    res = _http_post_json(
        f"{DARAJA_BASE}/mpesa/stkpush/v1/processrequest",
        body,
        {"Authorization": f"Bearer {token}"},
    )

    checkout_id = res.get("CheckoutRequestID", "")
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO bookings (
                ref, guest_name, phone, item_name, check_in_date, details,
                amount_kes, checkout_request_id, status, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
            """,
            (
                payload.ref,
                payload.guest_name,
                payload.phone,
                payload.item_name,
                payload.check_in_date,
                payload.details,
                payload.amount_kes,
                checkout_id,
                dt.datetime.now(dt.timezone.utc).isoformat(),
            ),
        )
    return {"ok": True, "checkout_request_id": checkout_id, "daraja": res}


@app.post("/api/mpesa/callback")
def mpesa_callback(
    body: dict[str, Any],
    x_webhook_secret: str | None = Header(default=None),
) -> dict[str, Any]:
    if WEBHOOK_SECRET and x_webhook_secret != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Invalid webhook secret")

    stk = body.get("Body", {}).get("stkCallback", {})
    checkout_id = str(stk.get("CheckoutRequestID", "")).strip()
    result_code = stk.get("ResultCode", -1)
    receipt = ""
    if result_code == 0:
        for item in stk.get("CallbackMetadata", {}).get("Item", []):
            if item.get("Name") == "MpesaReceiptNumber":
                receipt = str(item.get("Value", ""))
        new_status = "PAID"
    else:
        new_status = "FAILED"

    wa_dispatch: dict[str, Any] | None = None
    if checkout_id:
        with _connect() as conn:
            row = conn.execute(
                "SELECT * FROM bookings WHERE checkout_request_id = ?",
                (checkout_id,),
            ).fetchone()
            if row is not None:
                already_sent = row["wa_status"] in ("SENT", "DELIVERED", "READ", "QUEUED_DRY_RUN")
                conn.execute(
                    "UPDATE bookings SET mpesa_receipt = ?, status = ? WHERE checkout_request_id = ?",
                    (receipt or row["mpesa_receipt"], new_status, checkout_id),
                )
                if new_status == "PAID" and not already_sent:
                    booking = dict(row)
                    booking["mpesa_receipt"] = receipt
                    try:
                        wa_dispatch = send_whatsapp_message(
                            booking["phone"],
                            format_confirmation_message(booking),
                        )
                        conn.execute(
                            "UPDATE bookings SET wa_status = ?, wa_message_id = ? WHERE id = ?",
                            (wa_dispatch["status"], wa_dispatch["message_id"], booking["id"]),
                        )
                        if OWNER_WHATSAPP:
                            send_whatsapp_message(
                                OWNER_WHATSAPP,
                                f"[PAID] {booking['ref']} — {booking['guest_name']} paid KES {int(booking['amount_kes']):,} "
                                f"(M-Pesa {receipt}) for {booking['item_name']} ({booking['details']}).",
                            )
                    except Exception as exc:
                        logger.exception("WhatsApp confirmation failed for %s: %s", booking["ref"], exc)
                        conn.execute(
                            "UPDATE bookings SET wa_status = 'FAILED' WHERE id = ?",
                            (booking["id"],),
                        )

    return {"ResultCode": "0", "ResultDesc": "Accepted", "whatsapp": wa_dispatch}


@app.post("/api/webhooks/whatsapp-status")
def whatsapp_status_webhook(
    payload: WhatsAppStatusWebhook,
    x_webhook_secret: str | None = Header(default=None),
) -> dict[str, Any]:
    if WEBHOOK_SECRET and x_webhook_secret != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Invalid webhook secret")

    norm_status = payload.status.strip().upper()
    if norm_status not in {"SENT", "DELIVERED", "READ", "FAILED"}:
        raise HTTPException(status_code=400, detail="Unsupported status value")

    confirmed = 1 if (payload.reply_text and payload.reply_text.strip()) else 0
    with _connect() as conn:
        if confirmed:
            cur = conn.execute(
                "UPDATE bookings SET wa_status = ?, arrival_confirmed = 1 WHERE wa_message_id = ?",
                (norm_status, payload.message_id),
            )
        else:
            cur = conn.execute(
                "UPDATE bookings SET wa_status = ? WHERE wa_message_id = ?",
                (norm_status, payload.message_id),
            )
    return {"ok": True, "updated": cur.rowcount}


@app.post("/api/reminders/run-unconfirmed")
def run_day_before_reminders(target_date: str | None = None) -> dict[str, Any]:
    """Finds tomorrow's paid bookings without arrival confirmation and triggers voice call reminders."""
    eat_tz = dt.timezone(dt.timedelta(hours=3))
    tomorrow = target_date or (dt.datetime.now(eat_tz).date() + dt.timedelta(days=1)).isoformat()
    triggered: list[dict[str, Any]] = []
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM bookings
            WHERE status = 'PAID'
              AND check_in_date = ?
              AND arrival_confirmed = 0
              AND reminder_status = 'NONE'
            """,
            (tomorrow,),
        ).fetchall()
        for r in rows:
            booking = dict(r)
            call_res = trigger_arrival_voice_call(booking)
            conn.execute(
                "UPDATE bookings SET reminder_status = ? WHERE id = ?",
                (call_res["status"], booking["id"]),
            )
            triggered.append({"ref": booking["ref"], "phone": booking["phone"], **call_res})
    return {"ok": True, "target_date": tomorrow, "triggered_count": len(triggered), "triggered": triggered}


@app.get("/api/bookings")
def list_bookings() -> list[dict[str, Any]]:
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM bookings ORDER BY id DESC LIMIT 100").fetchall()
    return [dict(r) for r in rows]
