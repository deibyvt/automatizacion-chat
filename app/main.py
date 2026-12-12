"""Aplicación web: solo el webhook de WhatsApp (todo se maneja desde el chat).

    uvicorn app.main:app --reload
"""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse, Response

from app.bot.engine import process_incoming
from app.bot.messages import Incoming, Reply
from app.channels.whatsapp import parse_webhook, verify_signature, whatsapp
from app.config import now_local, settings
from app.db import init_db, session_scope
from app.flows import FlowDecryptError, decrypt_request, encrypt_response, handle_flow_request, load_private_key
from app.models import ProcessedMessage

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    if not whatsapp.configured:
        log.warning("WHATSAPP_TOKEN / WHATSAPP_PHONE_NUMBER_ID vacíos: el bot no enviará mensajes reales.")
    if not settings.admin_phones:
        log.warning("ADMIN_PHONES vacío: nadie tiene el menú de administración en WhatsApp.")
    if not settings.whatsapp_app_secret:
        log.warning("WHATSAPP_APP_SECRET vacío: no se valida la firma de los webhooks (solo para pruebas).")
    yield


app = FastAPI(title=f"Bot {settings.business_name}", lifespan=lifespan)


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/webhook")
def verify_webhook(request: Request):
    """Meta llama aquí una vez para validar la URL del webhook."""
    params = request.query_params
    if (
        params.get("hub.mode") == "subscribe"
        and settings.whatsapp_verify_token
        and params.get("hub.verify_token") == settings.whatsapp_verify_token
    ):
        return PlainTextResponse(params.get("hub.challenge", ""))
    raise HTTPException(status_code=403, detail="Token de verificación inválido")


@app.post("/webhook")
async def receive_webhook(request: Request, background: BackgroundTasks):
    body = await request.body()
    if settings.whatsapp_app_secret and not verify_signature(
        body, request.headers.get("X-Hub-Signature-256"), settings.whatsapp_app_secret
    ):
        raise HTTPException(status_code=401, detail="Firma inválida")
    try:
        payload = json.loads(body or b"{}")
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="JSON inválido")

    # Respondemos 200 de inmediato; el procesamiento va en segundo plano para que Meta no reintente.
    for inc in parse_webhook(payload):
        background.add_task(handle_incoming, inc)
    return {"ok": True}


@app.post("/flows")
async def flows_endpoint(request: Request):
    """Endpoint del calendario (WhatsApp Flows). Todo llega y sale cifrado."""
    body = await request.body()
    if settings.whatsapp_app_secret and not verify_signature(
        body, request.headers.get("X-Hub-Signature-256"), settings.whatsapp_app_secret
    ):
        return Response(status_code=432)  # código que WhatsApp espera para firma inválida
    try:
        req, aes_key, iv = decrypt_request(json.loads(body or b"{}"), load_private_key())
    except (FlowDecryptError, json.JSONDecodeError, FileNotFoundError, ValueError):
        log.exception("No se pudo descifrar la petición del calendario")
        return Response(status_code=421)  # WhatsApp vuelve a pedir la llave pública y reintenta
    with session_scope() as db:
        answer = handle_flow_request(db, req, now_local())
    return PlainTextResponse(encrypt_response(answer, aes_key, iv))


def handle_incoming(inc: Incoming) -> None:
    try:
        with session_scope() as db:
            if inc.message_id:
                if db.get(ProcessedMessage, inc.message_id):
                    return  # reintento de Meta: ya lo respondimos
                db.add(ProcessedMessage(id=inc.message_id))
                db.flush()
            replies = process_incoming(db, inc)
    except Exception:
        log.exception("Error procesando mensaje de %s", inc.phone)
        replies = [Reply("Uy, tuve un problema 😓. Intenta de nuevo en un momento o escribe *menu*.")]

    if inc.message_id:
        whatsapp.mark_read(inc.message_id)
    for reply in replies:
        to = reply.to or inc.phone  # las respuestas con `to` son avisos a otra persona
        try:
            whatsapp.send(to, reply)
        except Exception:
            # Ej.: a una trabajadora que no ha escrito en 24 h solo se le puede escribir con plantilla
            log.exception("No se pudo enviar el mensaje a %s", to)
