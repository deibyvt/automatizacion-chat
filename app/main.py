"""Aplicación web: webhook de WhatsApp + panel de administración.

    uvicorn app.main:app --reload
"""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.admin.routes import STATIC_DIR, router as admin_router
from app.bot.engine import process_incoming
from app.bot.messages import Incoming, Reply
from app.channels.whatsapp import parse_webhook, verify_signature, whatsapp
from app.config import settings
from app.db import init_db, session_scope
from app.models import ProcessedMessage

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    if not whatsapp.configured:
        log.warning("WHATSAPP_TOKEN / WHATSAPP_PHONE_NUMBER_ID vacíos: el bot no enviará mensajes reales.")
    if not settings.whatsapp_app_secret:
        log.warning("WHATSAPP_APP_SECRET vacío: no se valida la firma de los webhooks (solo para pruebas).")
    yield


app = FastAPI(title=f"Bot {settings.business_name}", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
app.include_router(admin_router)


@app.get("/", include_in_schema=False)
def home():
    return RedirectResponse("/admin")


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
        try:
            whatsapp.send(inc.phone, reply)
        except Exception:
            log.exception("No se pudo enviar la respuesta a %s", inc.phone)
