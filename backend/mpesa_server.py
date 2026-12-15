"""Production-ready FastAPI + Safaricom Daraja 3.0 M-Pesa STK Push backend for CoastBook KE.

Drop a client's real Daraja credentials into environment variables and run:
    uvicorn backend.mpesa_server:app --host 0.0.0.0 --port 8080
"""
from __future__ import annotations

import base64
import datetime as dt
import os
import sqlite3
from pathlib import Path
from typing import Any
from urllib import request
import json

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "coastbook.sqlite"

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

app = FastAPI(title="CoastBook KE — Direct Booking & M-Pesa API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bookings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ref TEXT UNIQUE NOT NULL,
                guest_name TEXT NOT NULL,
                phone TEXT NOT NULL,
                item_name TEXT NOT NULL,
                details TEXT NOT NULL,
                amount_kes INTEGER NOT NULL,
                checkout_request_id TEXT,
                mpesa_receipt TEXT,
                status TEXT NOT NULL DEFAULT 'PENDING',
                created_at TEXT NOT NULL
            )
            """
        )


init_db()


class StkRequest(BaseModel):
    ref: str
    guest_name: str
    phone: str = Field(..., pattern=r"^254[17]\d{8}$")
    item_name: str
    details: str
    amount_kes: int = Field(..., ge=1)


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
    req = request.Request(
        f"{DARAJA_BASE}/mpesa/stkpush/v1/processrequest",
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with request.urlopen(req, timeout=15) as resp:
        res = json.loads(resp.read().decode())

    checkout_id = res.get("CheckoutRequestID", "")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO bookings (ref, guest_name, phone, item_name, details, amount_kes, checkout_request_id, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
            """,
            (
                payload.ref,
                payload.guest_name,
                payload.phone,
                payload.item_name,
                payload.details,
                payload.amount_kes,
                checkout_id,
                dt.datetime.utcnow().isoformat(),
            ),
        )
    return {"ok": True, "checkout_request_id": checkout_id, "daraja": res}


@app.post("/api/mpesa/callback")
def mpesa_callback(body: dict[str, Any]) -> dict[str, str]:
    stk = body.get("Body", {}).get("stkCallback", {})
    checkout_id = stk.get("CheckoutRequestID", "")
    result_code = stk.get("ResultCode", -1)
    receipt = ""
    if result_code == 0:
        for item in stk.get("CallbackMetadata", {}).get("Item", []):
            if item.get("Name") == "MpesaReceiptNumber":
                receipt = str(item.get("Value", ""))
        status = "PAID"
    else:
        status = "FAILED"

    if checkout_id:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "UPDATE bookings SET mpesa_receipt = ?, status = ? WHERE checkout_request_id = ?",
                (receipt, status, checkout_id),
            )
    return {"ResultCode": "0", "ResultDesc": "Accepted"}


@app.get("/api/bookings")
def list_bookings() -> list[dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM bookings ORDER BY id DESC LIMIT 100").fetchall()
    return [dict(r) for r in rows]
