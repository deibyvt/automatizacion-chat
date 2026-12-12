import hashlib
import hmac
import json
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.bot.messages import Option, Reply
from app.channels.whatsapp import parse_webhook, render, verify_signature, whatsapp
from app.config import now_local, settings
from app.main import app
from app.models import Appointment, Client, Conversation, ProcessedMessage

AUTH = ("admin", "test")


def wa_payload(text=None, option=None, msg_id="wamid.1", phone="573001112233", name="Mari"):
    msg = {"from": phone, "id": msg_id, "timestamp": "0"}
    if option:
        msg |= {"type": "interactive", "interactive": {"type": "list_reply", "list_reply": {"id": option[0], "title": option[1]}}}
    else:
        msg |= {"type": "text", "text": {"body": text}}
    return {
        "object": "whatsapp_business_account",
        "entry": [{"changes": [{"value": {
            "messaging_product": "whatsapp",
            "contacts": [{"wa_id": phone, "profile": {"name": name}}],
            "messages": [msg],
        }}]}],
    }


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(whatsapp, "send", lambda to, reply: out.append((to, reply)))
    monkeypatch.setattr(whatsapp, "mark_read", lambda message_id: None)
    return out


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


# ---------------------------------------------------------------- WhatsApp


def test_parse_text_and_interactive():
    [inc] = parse_webhook(wa_payload("Hola"))
    assert (inc.phone, inc.text, inc.name, inc.message_id) == ("573001112233", "Hola", "Mari", "wamid.1")
    [inc] = parse_webhook(wa_payload(option=("srv_1", "Manicure")))
    assert inc.option_id == "srv_1" and inc.text == "Manicure"
    status_only = {"entry": [{"changes": [{"value": {"statuses": [{"id": "x", "status": "read"}]}}]}]}
    assert parse_webhook(status_only) == []


def test_render_text_buttons_and_list():
    assert render(Reply("hola"))["type"] == "text"
    buttons = render(Reply("¿Confirmo?", [Option("si", "✅ Confirmar"), Option("no", "No")]))
    assert buttons["interactive"]["type"] == "button"
    assert len(buttons["interactive"]["action"]["buttons"]) == 2

    many = [Option(f"o{i}", f"Una opción con título bastante largo {i}", "desc") for i in range(10)]
    lst = render(Reply("Elige", many, button="Ver opciones", footer="pie"))["interactive"]
    assert lst["type"] == "list"
    rows = lst["action"]["sections"][0]["rows"]
    assert len(rows) == 10 and all(len(r["title"]) <= 24 for r in rows)
    assert lst["footer"]["text"] == "pie"


def test_signature():
    body = b'{"a":1}'
    sig = "sha256=" + hmac.new(b"secreto", body, hashlib.sha256).hexdigest()
    assert verify_signature(body, sig, "secreto")
    assert not verify_signature(body, sig, "otro")
    assert not verify_signature(body, None, "secreto")


def test_webhook_verification(client):
    ok = client.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "verificame", "hub.challenge": "123"})
    assert ok.status_code == 200 and ok.text == "123"
    bad = client.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "nop", "hub.challenge": "123"})
    assert bad.status_code == 403


def test_webhook_replies_once_per_message(client, sent, db):
    r = client.post("/webhook", json=wa_payload("Hola"))
    assert r.status_code == 200
    assert len(sent) == 1 and sent[0][0] == "573001112233"
    assert "cómo te llamas" in sent[0][1].text

    client.post("/webhook", json=wa_payload("Hola"))  # Meta reintenta el mismo wamid
    assert len(sent) == 1
    assert db.get(ProcessedMessage, "wamid.1")


def test_webhook_rejects_bad_signature(client, sent, monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_app_secret", "secreto")
    body = json.dumps(wa_payload("Hola")).encode()
    assert client.post("/webhook", content=body, headers={"X-Hub-Signature-256": "sha256=malo"}).status_code == 401
    sig = "sha256=" + hmac.new(b"secreto", body, hashlib.sha256).hexdigest()
    assert client.post("/webhook", content=body, headers={"X-Hub-Signature-256": sig}).status_code == 200
    assert len(sent) == 1


# ---------------------------------------------------------------- panel


def test_admin_requires_password(client):
    assert client.get("/admin/agenda").status_code == 401
    assert client.get("/admin/agenda", auth=("admin", "mala")).status_code == 401


@pytest.mark.parametrize("path", ["/admin/agenda", "/admin/citas/nueva", "/admin/clientes", "/admin/conversaciones",
                                  "/admin/trabajadoras", "/admin/servicios", "/admin/trabajadoras/1",
                                  "/admin/servicios/1"])
def test_admin_pages_render(client, spa, path):
    r = client.get(path, auth=AUTH)
    assert r.status_code == 200, r.text
    assert "Spa" in r.text or settings.business_name in r.text


def test_admin_create_appointment_and_change_status(client, spa, db):
    day = now_local().date() + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    form = {"telefono": "57 300 123 4567", "nombre": "Lucía", "servicio": spa["mani"].id,
            "trabajadora": spa["ana"].id, "fecha": day.isoformat(), "hora": "10:00", "notas": "francés"}
    r = client.post("/admin/citas/nueva", data=form, auth=AUTH, follow_redirects=False)
    assert r.status_code == 303, r.text
    appt = db.scalar(select(Appointment))
    assert appt.client.phone == "573001234567" and appt.client.name == "Lucía"

    r = client.post("/admin/citas/nueva", data=form, auth=AUTH)  # mismo horario: debe fallar
    assert "Se cruza" in r.text

    page = client.get(f"/admin/agenda?fecha={day.isoformat()}", auth=AUTH)
    assert "Lucía" in page.text and "francés" in page.text

    client.post(f"/admin/citas/{appt.id}/estado", data={"estado": "completada"}, auth=AUTH)
    db.expire_all()
    assert db.get(Appointment, appt.id).status == "completada"

    slots = client.get("/admin/api/disponibilidad", params={"servicio": spa["mani"].id, "trabajadora": spa["ana"].id,
                                                            "fecha": day.isoformat()}, auth=AUTH).json()
    assert "10:00" not in [s["hora"] for s in slots] and "11:00" in [s["hora"] for s in slots]


def test_admin_edit_staff_hours_and_time_off(client, spa, db):
    form = {"nombre": "Ana María", "activa": "on", "servicios": [str(spa["mani"].id)],
            "d0_b1_ini": "08:00", "d0_b1_fin": "12:00", "d2_b1_ini": "13:00", "d2_b1_fin": "20:00"}
    r = client.post(f"/admin/trabajadoras/{spa['ana'].id}", data=form, auth=AUTH, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    ana = db.get(type(spa["ana"]), spa["ana"].id)
    assert ana.name == "Ana María"
    assert [(h.weekday, h.start.hour, h.end.hour) for h in ana.hours] == [(0, 8, 12), (2, 13, 20)]
    assert [s.name for s in ana.services] == ["Manicure"]

    r = client.post(f"/admin/trabajadoras/{ana.id}/bloqueos",
                    data={"inicio": "2030-01-06T08:00", "fin": "2030-01-10T20:00", "motivo": "Vacaciones"},
                    auth=AUTH, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert db.get(type(spa["ana"]), ana.id).time_off[0].reason == "Vacaciones"


def test_admin_conversation_release(client, spa, sent, db):
    client.post("/webhook", json=wa_payload("Hola", msg_id="a"))
    client.post("/webhook", json=wa_payload("Sofía", msg_id="b"))
    client.post("/webhook", json=wa_payload(option=("humano", "🙋 Hablar con alguien"), msg_id="c"))
    db.expire_all()
    assert db.get(Conversation, "573001112233").state == "humano"
    page = client.get("/admin/conversaciones", auth=AUTH)
    assert "Esperando a una persona" in page.text and "Sofía" in page.text

    client.post("/admin/conversaciones/573001112233/bot", auth=AUTH)
    db.expire_all()
    assert db.get(Conversation, "573001112233").state == "inicio"
    assert db.scalar(select(Client)).name == "Sofía"
