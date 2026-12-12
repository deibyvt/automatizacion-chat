"""Configuración leída de variables de entorno (archivo .env)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()


def _int(name: str, default: int) -> int:
    value = os.getenv(name)
    return int(value) if value not in (None, "") else default


@dataclass
class Settings:
    # Negocio
    business_name: str = os.getenv("BUSINESS_NAME", "Spa de Uñas")
    business_info: str = os.getenv(
        "BUSINESS_INFO",
        "📍 Calle 00 # 00-00, Ciudad\\n🕘 Lunes a viernes 9:00 am - 7:00 pm\\n🕘 Sábados 9:00 am - 3:00 pm",
    )
    timezone: str = os.getenv("TIMEZONE", "America/Bogota")

    # Base de datos (SQLite por defecto; acepta PostgreSQL: postgresql+psycopg://...)
    database_url: str = os.getenv("DATABASE_URL", "sqlite:///./data/spa.db")

    # Reglas de agenda
    slot_minutes: int = _int("SLOT_MINUTES", 30)  # cada cuánto se ofrece un horario
    booking_days_ahead: int = _int("BOOKING_DAYS_AHEAD", 14)  # hasta cuántos días adelante se agenda
    min_lead_minutes: int = _int("MIN_LEAD_MINUTES", 60)  # anticipación mínima para agendar
    cancel_min_hours: int = _int("CANCEL_MIN_HOURS", 3)  # el cliente puede cancelar hasta X horas antes

    # Conversación
    session_timeout_minutes: int = _int("SESSION_TIMEOUT_MINUTES", 30)
    human_handoff_hours: int = _int("HUMAN_HANDOFF_HOURS", 12)  # bot en pausa cuando piden una persona

    # WhatsApp Cloud API (Meta)
    whatsapp_token: str = os.getenv("WHATSAPP_TOKEN", "")
    whatsapp_phone_number_id: str = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")
    whatsapp_verify_token: str = os.getenv("WHATSAPP_VERIFY_TOKEN", "")
    whatsapp_app_secret: str = os.getenv("WHATSAPP_APP_SECRET", "")
    whatsapp_api_version: str = os.getenv("WHATSAPP_API_VERSION", "v23.0")
    whatsapp_waba_id: str = os.getenv("WHATSAPP_WABA_ID", "")  # solo para crear el Flow con el script

    # Calendario nativo (WhatsApp Flows). Sin FLOW_ID el bot usa listas para elegir el día.
    whatsapp_flow_id: str = os.getenv("WHATSAPP_FLOW_ID", "")
    whatsapp_flow_mode: str = os.getenv("WHATSAPP_FLOW_MODE", "published")  # published | draft (pruebas)
    flow_private_key: str = os.getenv("FLOW_PRIVATE_KEY", "data/flow_private.pem")  # ruta o texto PEM
    flow_private_key_password: str = os.getenv("FLOW_PRIVATE_KEY_PASSWORD", "")
    flow_json_version: str = os.getenv("FLOW_JSON_VERSION", "6.1")

    # Celulares de la dueña/administración (separados por coma, formato 573001234567).
    # Estos números ven el menú de administración en WhatsApp.
    admin_phones_raw: str = os.getenv("ADMIN_PHONES", "")

    @property
    def info_text(self) -> str:
        # En el .env los saltos de línea se escriben como \n
        return self.business_info.replace("\\n", "\n")

    @property
    def admin_phones(self) -> set[str]:
        return {"".join(c for c in p if c.isdigit()) for p in self.admin_phones_raw.split(",") if p.strip()}

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


settings = Settings()


def now_local() -> datetime:
    """Hora actual en la zona del negocio, sin tzinfo (así se guarda en la base)."""
    return datetime.now(settings.tz).replace(tzinfo=None, microsecond=0)
