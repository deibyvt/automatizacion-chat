"""Calendario nativo de WhatsApp (WhatsApp Flows).

Cómo funciona:
  1. Tras elegir servicio y profesional, el bot manda un mensaje con el botón "Abrir calendario".
     El mensaje ya trae los días sin cupo, así que el calendario los muestra deshabilitados.
  2. La clienta toca un día -> WhatsApp llama a POST /flows (cifrado) y respondemos los horarios libres.
  3. Elige la hora y toca "Confirmar cita" -> /flows agenda la cita y cierra el calendario.
  4. WhatsApp avisa al webhook que el calendario terminó y el bot manda la confirmación en el chat.

Meta exige cifrar lo que va y viene de /flows: llave RSA para la llave AES de cada mensaje y AES-GCM
para el contenido. La llave pública se registra en Meta con `python -m app.flows_setup`.

Documentación: https://developers.facebook.com/docs/whatsapp/flows
"""

from __future__ import annotations

import base64
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from sqlalchemy.orm import Session

from app import availability
from app.booking import BookingError, book_slot, get_or_create_client
from app.config import settings
from app.formatting import dia_largo, hora
from app.models import Conversation, Service, Staff

FIRST_SCREEN = "FECHA"
CALENDAR_STATE = "calendario"
MAX_HOURS = 20  # límite de opciones de un RadioButtonsGroup


# ---------------------------------------------------------------- definición del Flow


def flow_json() -> dict:
    """Pantallas del calendario. Se sube a Meta con el script o pegándolo en el editor de Flows."""
    return {
        "version": settings.flow_json_version,
        "data_api_version": "3.0",
        "routing_model": {"FECHA": ["HORA"], "HORA": []},
        "screens": [
            {
                "id": "FECHA",
                "title": "Elige el día",
                "data": {
                    "resumen": {"type": "string", "__example__": "Manicure · con Ana"},
                    "min_date": {"type": "string", "__example__": "2025-12-15"},
                    "max_date": {"type": "string", "__example__": "2025-12-29"},
                    "unavailable_dates": {
                        "type": "array",
                        "items": {"type": "string"},
                        "__example__": ["2025-12-21"],
                    },
                },
                "layout": {
                    "type": "SingleColumnLayout",
                    "children": [
                        {"type": "TextSubheading", "text": "${data.resumen}"},
                        {
                            "type": "CalendarPicker",
                            "name": "fecha",
                            "label": "Día de la cita",
                            "helper-text": "Los días en gris no tienen cupo",
                            "required": True,
                            "min-date": "${data.min_date}",
                            "max-date": "${data.max_date}",
                            "unavailable-dates": "${data.unavailable_dates}",
                        },
                        {
                            "type": "Footer",
                            "label": "Ver horarios",
                            "on-click-action": {"name": "data_exchange", "payload": {"fecha": "${form.fecha}"}},
                        },
                    ],
                },
            },
            {
                "id": "HORA",
                "title": "Elige la hora",
                "terminal": True,
                "success": True,
                "data": {
                    "titulo": {"type": "string", "__example__": "Lunes 15 de diciembre"},
                    "fecha": {"type": "string", "__example__": "2025-12-15"},
                    "horas": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"id": {"type": "string"}, "title": {"type": "string"}},
                        },
                        "__example__": [{"id": "0900", "title": "9:00 am"}],
                    },
                },
                "layout": {
                    "type": "SingleColumnLayout",
                    "children": [
                        {"type": "TextSubheading", "text": "${data.titulo}"},
                        {
                            "type": "RadioButtonsGroup",
                            "name": "hora",
                            "label": "Horarios libres",
                            "required": True,
                            "data-source": "${data.horas}",
                        },
                        {
                            "type": "Footer",
                            "label": "Confirmar cita",
                            "on-click-action": {
                                "name": "data_exchange",
                                "payload": {"fecha": "${data.fecha}", "hora": "${form.hora}"},
                            },
                        },
                    ],
                },
            },
        ],
    }


# ---------------------------------------------------------------- datos de las pantallas


def _staff_id(conv: Conversation) -> int | None:
    return conv.data.get("staff_id") or None


def calendar_data(db: Session, conv: Conversation, now: datetime) -> dict:
    """Datos de la pantalla FECHA: rango de días y cuáles no tienen cupo."""
    service = db.get(Service, conv.data["service_id"])
    staff_id = _staff_id(conv)
    who = f"con {db.get(Staff, staff_id).name}" if staff_id else "con la primera disponible"
    free = {d for d, _ in availability.available_days(db, service.id, staff_id, now)}
    first, last = now.date(), now.date() + timedelta(days=settings.booking_days_ahead)
    all_days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    return {
        "resumen": f"{service.name} · {who}",
        "min_date": first.isoformat(),
        "max_date": last.isoformat(),
        "unavailable_dates": [d.isoformat() for d in all_days if d not in free],
        "has_free_days": bool(free),
    }


def hours_data(db: Session, conv: Conversation, day: date, now: datetime) -> dict:
    """Datos de la pantalla HORA: horarios libres de ese día."""
    slots = availability.available_slots(db, conv.data["service_id"], day, _staff_id(conv), now)
    return {
        "titulo": dia_largo(day).capitalize(),
        "fecha": day.isoformat(),
        "horas": [{"id": f"{s.start:%H%M}", "title": hora(s.start)} for s in slots[:MAX_HOURS]],
    }


def new_flow_token(phone: str) -> str:
    import secrets

    return f"{phone}.{secrets.token_urlsafe(9)}"


def conversation_for_token(db: Session, token: str) -> Conversation | None:
    phone = (token or "").split(".", 1)[0]
    conv = db.get(Conversation, phone) if phone else None
    if conv is None or conv.state != CALENDAR_STATE or conv.data.get("flow_token") != token:
        return None
    return conv


# ---------------------------------------------------------------- respuestas a WhatsApp


def handle_flow_request(db: Session, req: dict, now: datetime) -> dict:
    """Responde a una petición (ya descifrada) de WhatsApp Flows."""
    action = req.get("action")
    if action == "ping":
        return {"data": {"status": "active"}}
    data = req.get("data") or {}
    if data.get("error"):  # WhatsApp nos avisa de un error en el celular
        return {"data": {"acknowledged": True}}

    screen = req.get("screen") or FIRST_SCREEN
    conv = conversation_for_token(db, req.get("flow_token", ""))
    if conv is None:
        return {"screen": screen, "data": {"error_message": "Este calendario ya no está activo. Escribe *menu* en el chat."}}

    if action in ("INIT", "BACK") or (action == "data_exchange" and screen == "FECHA" and not data.get("fecha")):
        return {"screen": "FECHA", "data": _without_flags(calendar_data(db, conv, now))}

    if action == "data_exchange" and screen == "FECHA":
        day = date.fromisoformat(data["fecha"][:10])
        hours = hours_data(db, conv, day, now)
        if not hours["horas"]:
            fecha = _without_flags(calendar_data(db, conv, now))
            return {"screen": "FECHA", "data": {**fecha, "error_message": "Ese día ya no tiene cupo 😕 Elige otro."}}
        return {"screen": "HORA", "data": hours}

    if action == "data_exchange" and screen == "HORA":
        day = date.fromisoformat(data["fecha"][:10])
        hhmm = str(data.get("hora", ""))
        start = datetime.combine(day, time(int(hhmm[:2]), int(hhmm[2:4])))
        client = get_or_create_client(db, conv.phone)
        try:
            appt = book_slot(db, client, conv.data["service_id"], start, _staff_id(conv), now=now)
        except (BookingError, ValueError):
            hours = hours_data(db, conv, day, now)
            return {"screen": "HORA", "data": {**hours, "error_message": "Esa hora se acaba de ocupar 😕 Elige otra."}}
        token = conv.data["flow_token"]
        conv.state, conv.data = "inicio", {}
        db.commit()
        return {
            "screen": "SUCCESS",
            "data": {"extension_message_response": {"params": {"flow_token": token, "cita": str(appt.id)}}},
        }

    return {"screen": screen, "data": {"error_message": "No entendí la solicitud. Intenta de nuevo."}}


def _without_flags(data: dict) -> dict:
    return {k: v for k, v in data.items() if k != "has_free_days"}


# ---------------------------------------------------------------- cifrado


class FlowDecryptError(Exception):
    """No se pudo descifrar (WhatsApp responde volviendo a pedir la llave pública: HTTP 421)."""


def load_private_key():
    raw = settings.flow_private_key
    pem = raw.replace("\\n", "\n").encode() if raw.strip().startswith("-----BEGIN") else Path(raw).read_bytes()
    password = settings.flow_private_key_password.encode() or None
    return serialization.load_pem_private_key(pem, password=password)


def decrypt_request(body: dict, private_key) -> tuple[dict, bytes, bytes]:
    try:
        aes_key = private_key.decrypt(
            base64.b64decode(body["encrypted_aes_key"]),
            padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
        )
        iv = base64.b64decode(body["initial_vector"])
        encrypted = base64.b64decode(body["encrypted_flow_data"])
        decryptor = Cipher(algorithms.AES(aes_key), modes.GCM(iv, encrypted[-16:])).decryptor()
        plain = decryptor.update(encrypted[:-16]) + decryptor.finalize()
        return json.loads(plain), aes_key, iv
    except Exception as exc:  # noqa: BLE001 - cualquier falla aquí es "no se pudo descifrar"
        raise FlowDecryptError(str(exc)) from exc


def encrypt_response(payload: dict, aes_key: bytes, iv: bytes) -> str:
    flipped_iv = bytes(b ^ 0xFF for b in iv)
    encryptor = Cipher(algorithms.AES(aes_key), modes.GCM(flipped_iv)).encryptor()
    data = encryptor.update(json.dumps(payload).encode()) + encryptor.finalize() + encryptor.tag
    return base64.b64encode(data).decode()
