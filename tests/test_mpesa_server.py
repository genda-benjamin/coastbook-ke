from __future__ import annotations

import datetime as dt
import importlib
import os
import sys
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_app(tmp_path: Path):
    os.environ["COASTBOOK_DB_PATH"] = str(tmp_path / "test_coastbook.sqlite")
    os.environ.pop("DIAL_API_KEY", None)
    os.environ.pop("WA_CLOUD_TOKEN", None)
    os.environ.pop("COASTBOOK_WEBHOOK_SECRET", None)
    import backend.mpesa_server as mod
    return importlib.reload(mod)


def test_daraja_callback_triggers_idempotent_whatsapp_and_status_and_voice_reminder(tmp_path: Path):
    mod = _load_app(tmp_path)
    client = TestClient(mod.app)

    tomorrow = (dt.datetime.now(dt.timezone(dt.timedelta(hours=3))).date() + dt.timedelta(days=1)).isoformat()

    # Seed a pending booking (simulating after /api/mpesa/stkpush)
    with mod._connect() as conn:
        conn.execute(
            """
            INSERT INTO bookings (ref, guest_name, phone, item_name, check_in_date, details, amount_kes, checkout_request_id, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
            """,
            (
                "CB-9001",
                "Amina Hassan",
                "254705506888",
                "Oceanfront Garden Suite",
                tomorrow,
                f"{tomorrow} · 2 nights",
                14500,
                "ws_CO_TEST_12345",
                "2026-12-17T06:00:00+00:00",
            ),
        )

    callback_payload = {
        "Body": {
            "stkCallback": {
                "CheckoutRequestID": "ws_CO_TEST_12345",
                "ResultCode": 0,
                "CallbackMetadata": {
                    "Item": [{"Name": "MpesaReceiptNumber", "Value": "SLH9P4Q2RT"}]
                },
            }
        }
    }

    with patch.object(
        mod,
        "send_whatsapp_message",
        return_value={"provider": "dial", "status": "SENT", "message_id": "dial_msg_001"},
    ) as mock_wa:
        # 1. First Daraja callback -> updates PAID + sends WhatsApp confirmation
        r1 = client.post("/api/mpesa/callback", json=callback_payload)
        assert r1.status_code == 200
        assert r1.json()["whatsapp"]["message_id"] == "dial_msg_001"
        assert mock_wa.call_count == 1

        # 2. Duplicate Safaricom callback retry -> idempotent, must NOT double-send WhatsApp
        r2 = client.post("/api/mpesa/callback", json=callback_payload)
        assert r2.status_code == 200
        assert r2.json()["whatsapp"] is None
        assert mock_wa.call_count == 1

    # 3. Delivery/read receipt webhook updates wa_status
    r3 = client.post(
        "/api/webhooks/whatsapp-status",
        json={"message_id": "dial_msg_001", "status": "READ"},
    )
    assert r3.status_code == 200
    assert r3.json()["updated"] == 1

    bookings = client.get("/api/bookings").json()
    assert bookings[0]["status"] == "PAID"
    assert bookings[0]["mpesa_receipt"] == "SLH9P4Q2RT"
    assert bookings[0]["wa_status"] == "READ"
    assert bookings[0]["arrival_confirmed"] == 0

    # 4. Day-before arrival reminder rings unconfirmed guest once
    with patch.object(
        mod,
        "trigger_arrival_voice_call",
        return_value={"provider": "dial_voice", "status": "CALL_INITIATED", "call_id": "call_001"},
    ) as mock_call:
        r4 = client.post("/api/reminders/run-unconfirmed", params={"target_date": tomorrow})
        assert r4.status_code == 200
        assert r4.json()["triggered_count"] == 1
        assert mock_call.call_count == 1

        # Second run does not double-call
        r5 = client.post("/api/reminders/run-unconfirmed", params={"target_date": tomorrow})
        assert r5.status_code == 200
        assert r5.json()["triggered_count"] == 0
        assert mock_call.call_count == 1
