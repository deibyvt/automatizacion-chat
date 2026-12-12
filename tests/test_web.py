import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient

from app.bot.messages import Option, Reply
from app.channels.whatsapp import parse_webhook, render, verify_signature, whatsapp
from app.config import settings
from app.main import app
from app.models import ProcessedMessage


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


# ---------------------------------------------------------------- avisos a otros números


def test_notices_go_to_other_numbers(client, sent, spa):
    from tests.conftest import OWNER

    client.post("/webhook", json=wa_payload("Hola", msg_id="a"))
    client.post("/webhook", json=wa_payload("Sofía", msg_id="b"))
    client.post("/webhook", json=wa_payload(option=("humano", "🙋 Hablar con alguien"), msg_id="c"))
    to_owner = [r for to, r in sent if to == OWNER]
    assert len(to_owner) == 1 and "Sofía" in to_owner[0].text


def test_no_web_panel(client):
    assert client.get("/admin").status_code == 404
