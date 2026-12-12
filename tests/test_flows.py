"""Calendario de WhatsApp (Flows): mensaje, endpoint cifrado y confirmación."""

import base64
import json
import os
from datetime import datetime

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.bot.engine import process_incoming
from app.bot.messages import Incoming
from app.channels.whatsapp import render, whatsapp
from app.config import settings
from app.flows import flow_json
from app.main import app
from app.models import Appointment, Conversation

from tests.conftest import BEA_PHONE, NOW
from tests.test_bot import Chat
from tests.test_web import wa_payload

CLIENT = "573001112233"


@pytest.fixture
def rsa_key(tmp_path, monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "flow_private.pem"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    monkeypatch.setattr(settings, "flow_private_key", str(path))
    monkeypatch.setattr(settings, "whatsapp_flow_id", "999")
    return key


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(whatsapp, "send", lambda to, reply: out.append((to, reply)))
    monkeypatch.setattr(whatsapp, "mark_read", lambda message_id: None)
    return out


def meta_call(client, key, payload):
    """Cifra como lo hace WhatsApp, llama a /flows y descifra la respuesta."""
    aes_key, iv = os.urandom(16), os.urandom(16)
    enc = Cipher(algorithms.AES(aes_key), modes.GCM(iv)).encryptor()
    data = enc.update(json.dumps(payload).encode()) + enc.finalize() + enc.tag
    body = {
        "encrypted_flow_data": base64.b64encode(data).decode(),
        "encrypted_aes_key": base64.b64encode(key.public_key().encrypt(
            aes_key, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
        )).decode(),
        "initial_vector": base64.b64encode(iv).decode(),
    }
    resp = client.post("/flows", json=body)
    assert resp.status_code == 200, resp.text
    raw = base64.b64decode(resp.text)
    flipped = bytes(b ^ 0xFF for b in iv)
    dec = Cipher(algorithms.AES(aes_key), modes.GCM(flipped, raw[-16:])).decryptor()
    return json.loads(dec.update(raw[:-16]) + dec.finalize())


def start_booking(db):
    chat = Chat(db, CLIENT)
    chat.say("hola")
    chat.say("Sofía")
    chat.tap("Agendar")
    chat.tap("Manicure")
    chat.tap("Bea")
    return chat


def test_client_gets_calendar_with_unavailable_days(db, spa, rsa_key):
    chat = start_booking(db)
    [reply] = chat.last
    assert reply.flow and "Abrir calendario" in reply.text
    data = reply.flow["data"]
    assert data["min_date"] == "2025-12-15" and data["max_date"] == "2025-12-29"
    assert "2025-12-20" in data["unavailable_dates"] and "2025-12-16" not in data["unavailable_dates"]  # sábado / martes

    body = render(reply)["interactive"]
    params = body["action"]["parameters"]
    assert body["type"] == "flow" and params["flow_id"] == "999" and params["flow_action"] == "navigate"
    assert params["flow_action_payload"]["screen"] == "FECHA" and params["flow_token"].startswith(CLIENT)


def test_full_calendar_booking(db, spa, rsa_key, sent, monkeypatch):
    monkeypatch.setattr("app.main.now_local", lambda: NOW)
    chat = start_booking(db)
    token = chat.last[0].flow["token"]

    with TestClient(app) as client:
        assert meta_call(client, rsa_key, {"action": "ping", "version": "3.0"}) == {"data": {"status": "active"}}

        hours = meta_call(client, rsa_key, {"action": "data_exchange", "screen": "FECHA", "flow_token": token,
                                             "data": {"fecha": "2025-12-16"}, "version": "3.0"})
        assert hours["screen"] == "HORA"
        assert hours["data"]["horas"][0] == {"id": "0900", "title": "9:00 am"}

        done = meta_call(client, rsa_key, {"action": "data_exchange", "screen": "HORA", "flow_token": token,
                                            "data": {"fecha": "2025-12-16", "hora": "1000"}, "version": "3.0"})
        assert done["screen"] == "SUCCESS"
        params = done["data"]["extension_message_response"]["params"]
        assert params["flow_token"] == token

        appt = db.scalar(select(Appointment))
        assert appt.start == datetime(2025, 12, 16, 10) and appt.staff.name == "Bea"

        # Volver a usar el mismo calendario no agenda dos veces
        again = meta_call(client, rsa_key, {"action": "data_exchange", "screen": "HORA", "flow_token": token,
                                             "data": {"fecha": "2025-12-16", "hora": "1100"}, "version": "3.0"})
        assert "error_message" in again["data"]

        # WhatsApp avisa al webhook que el calendario terminó -> confirmación + aviso a Bea
        nfm = wa_payload(msg_id="flow1")
        nfm["entry"][0]["changes"][0]["value"]["messages"][0] |= {
            "type": "interactive",
            "interactive": {"type": "nfm_reply", "nfm_reply": {"name": "flow", "body": "Sent",
                                                                "response_json": json.dumps(params)}},
        }
        nfm["entry"][0]["changes"][0]["value"]["messages"][0].pop("text", None)
        client.post("/webhook", json=nfm)

    to_client = [r for to, r in sent if to == CLIENT]
    assert to_client and "quedó agendada" in to_client[-1].text
    assert any(to == BEA_PHONE and "Nueva cita" in r.text for to, r in sent)


def test_day_filled_meanwhile_returns_to_calendar(db, spa, rsa_key):
    from app.flows import handle_flow_request

    chat = start_booking(db)
    token = chat.last[0].flow["token"]
    # Sábado: Bea no trabaja
    answer = handle_flow_request(db, {"action": "data_exchange", "screen": "FECHA", "flow_token": token,
                                      "data": {"fecha": "2025-12-20"}}, NOW)
    assert answer["screen"] == "FECHA" and "error_message" in answer["data"]


def test_typing_instead_of_calendar_shows_list(db, spa, rsa_key):
    chat = start_booking(db)
    chat.say("lista")
    assert "en una lista" in chat.text and any(t.startswith("Mañana") for t in chat.titles)


def test_console_never_gets_calendar(db, spa, rsa_key):
    for text in ["hola", "Sofía", "1", "Manicure", "Bea"]:
        replies = process_incoming(db, Incoming(phone=CLIENT, text=text, channel="console"), now=NOW)
    assert not replies[0].flow and "¿Qué día" in replies[0].text


def test_bad_encryption_returns_421(rsa_key):
    with TestClient(app) as client:
        resp = client.post("/flows", json={"encrypted_flow_data": "eA==", "encrypted_aes_key": "eA==",
                                           "initial_vector": "eA=="})
    assert resp.status_code == 421


def test_flow_json_shape():
    flow = flow_json()
    ids = [s["id"] for s in flow["screens"]]
    assert ids == ["FECHA", "HORA"] and flow["routing_model"] == {"FECHA": ["HORA"], "HORA": []}
    picker = flow["screens"][0]["layout"]["children"][1]
    assert picker["type"] == "CalendarPicker" and picker["unavailable-dates"] == "${data.unavailable_dates}"


def test_calendar_state_saved(db, spa, rsa_key):
    start_booking(db)
    conv = db.get(Conversation, CLIENT)
    assert conv.state == "calendario" and conv.data["flow_token"].startswith(CLIENT)
