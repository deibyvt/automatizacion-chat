"""Canal WhatsApp Cloud API (Meta). Sin intermediarios ni membresías.

Documentación: https://developers.facebook.com/docs/whatsapp/cloud-api
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging

import httpx

from app.bot.messages import Incoming, Reply
from app.config import settings

log = logging.getLogger(__name__)

# Límites de WhatsApp para mensajes interactivos
MAX_BUTTONS = 3
BUTTON_TITLE = 20
ROW_TITLE = 24
ROW_DESCRIPTION = 72
LIST_BUTTON = 20
INTERACTIVE_BODY = 1024
TEXT_BODY = 4096
FOOTER = 60
FLOW_CTA = 20

FLOW_DONE = "__flow_done"  # option_id con el que llega un calendario terminado


def _cut(text: str | None, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ---------------------------------------------------------------- entrada


def verify_signature(body: bytes, signature_header: str | None, app_secret: str) -> bool:
    """Valida X-Hub-Signature-256 para asegurar que el webhook viene de Meta."""
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header.removeprefix("sha256="))


def parse_webhook(payload: dict) -> list[Incoming]:
    """Extrae los mensajes entrantes. Ignora estados (entregado/leído) y otros eventos."""
    messages: list[Incoming] = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            names = {c.get("wa_id"): (c.get("profile") or {}).get("name") for c in value.get("contacts", [])}
            for msg in value.get("messages", []):
                kind = msg.get("type", "")
                phone = msg.get("from", "")
                inc = Incoming(phone=phone, name=names.get(phone), message_id=msg.get("id"), kind=kind)
                if kind == "text":
                    inc.text = msg.get("text", {}).get("body", "")
                elif kind == "interactive":
                    data = msg.get("interactive", {})
                    if data.get("type") == "nfm_reply":  # terminó un calendario (WhatsApp Flow)
                        try:
                            inc.flow_data = json.loads(data.get("nfm_reply", {}).get("response_json") or "{}")
                        except json.JSONDecodeError:
                            inc.flow_data = {}
                        inc.kind, inc.option_id, inc.text = "flow", FLOW_DONE, "[calendario completado]"
                    else:
                        reply = data.get("button_reply") or data.get("list_reply") or {}
                        inc.option_id = reply.get("id")
                        inc.text = reply.get("title", "")
                elif kind == "button":  # respuesta rápida de una plantilla
                    inc.option_id = msg.get("button", {}).get("payload")
                    inc.text = msg.get("button", {}).get("text", "")
                elif kind in ("image", "video", "document"):
                    inc.text = msg.get(kind, {}).get("caption", "")
                messages.append(inc)
    return messages


# ---------------------------------------------------------------- salida


def render(reply: Reply) -> dict:
    """Convierte un Reply en el cuerpo de mensaje de la API (texto, botones o lista)."""
    options = reply.options
    if reply.flow:
        return {"type": "interactive", "interactive": render_flow(reply)}
    if not options:
        return {"type": "text", "text": {"body": _cut(reply.text, TEXT_BODY), "preview_url": False}}

    interactive: dict = {"body": {"text": _cut(reply.text, INTERACTIVE_BODY)}}
    if reply.footer:
        interactive["footer"] = {"text": _cut(reply.footer, FOOTER)}

    if len(options) <= MAX_BUTTONS and all(len(o.title) <= BUTTON_TITLE for o in options):
        interactive["type"] = "button"
        interactive["action"] = {
            "buttons": [{"type": "reply", "reply": {"id": o.id, "title": o.title}} for o in options]
        }
    else:
        rows = []
        for o in options[:10]:
            row = {"id": o.id, "title": _cut(o.title, ROW_TITLE)}
            if o.description:
                row["description"] = _cut(o.description, ROW_DESCRIPTION)
            rows.append(row)
        interactive["type"] = "list"
        interactive["action"] = {
            "button": _cut(reply.button, LIST_BUTTON),
            "sections": [{"title": "Opciones", "rows": rows}],
        }
    return {"type": "interactive", "interactive": interactive}


def render_flow(reply: Reply) -> dict:
    flow = reply.flow or {}
    parameters = {
        "flow_message_version": "3",
        "flow_token": flow["token"],
        "flow_id": settings.whatsapp_flow_id,
        "flow_cta": _cut(flow.get("cta", "Abrir"), FLOW_CTA),
        "flow_action": "navigate",
        "flow_action_payload": {"screen": flow["screen"], "data": flow["data"]},
    }
    if settings.whatsapp_flow_mode == "draft":
        parameters["mode"] = "draft"  # para probar un Flow sin publicar
    interactive = {
        "type": "flow",
        "body": {"text": _cut(reply.text, INTERACTIVE_BODY)},
        "action": {"name": "flow", "parameters": parameters},
    }
    if reply.footer:
        interactive["footer"] = {"text": _cut(reply.footer, FOOTER)}
    return interactive


class WhatsAppClient:
    def __init__(self) -> None:
        self._http = httpx.Client(timeout=15)

    @property
    def configured(self) -> bool:
        return bool(settings.whatsapp_token and settings.whatsapp_phone_number_id)

    @property
    def _url(self) -> str:
        return (
            f"https://graph.facebook.com/{settings.whatsapp_api_version}/"
            f"{settings.whatsapp_phone_number_id}/messages"
        )

    def _post(self, body: dict) -> dict | None:
        if not self.configured:
            log.warning("WhatsApp no configurado; mensaje NO enviado: %s", body)
            return None
        resp = self._http.post(
            self._url, json=body, headers={"Authorization": f"Bearer {settings.whatsapp_token}"}
        )
        if resp.status_code >= 400:
            log.error("Error de WhatsApp %s: %s", resp.status_code, resp.text)
            resp.raise_for_status()
        return resp.json()

    def send(self, to: str, reply: Reply) -> dict | None:
        body = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to, **render(reply)}
        return self._post(body)

    def send_text(self, to: str, text: str) -> dict | None:
        return self.send(to, Reply(text=text))

    def mark_read(self, message_id: str) -> None:
        try:
            self._post({"messaging_product": "whatsapp", "status": "read", "message_id": message_id})
        except httpx.HTTPError:
            pass  # no es crítico


# Cliente compartido por el webhook
whatsapp = WhatsAppClient()
