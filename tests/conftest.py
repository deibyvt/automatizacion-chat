from __future__ import annotations

import os
from datetime import datetime, time

import pytest

# Configuración de pruebas antes de importar la app
os.environ["DATABASE_URL"] = "sqlite://"
os.environ["ADMIN_PHONES"] = ""
os.environ["WHATSAPP_TOKEN"] = ""
os.environ["WHATSAPP_PHONE_NUMBER_ID"] = ""
os.environ["WHATSAPP_APP_SECRET"] = ""
os.environ["WHATSAPP_VERIFY_TOKEN"] = "verificame"

from app import db as dbmod  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import Base, SessionLocal  # noqa: E402
from app.models import Service, Staff, WorkingHours  # noqa: E402

# Lunes 15 de diciembre de 2025, 8:00 am
NOW = datetime(2025, 12, 15, 8, 0)
OWNER = "573009990000"
ANA_PHONE = "573000000001"
BEA_PHONE = "573000000002"


@pytest.fixture(autouse=True)
def _fresh_db(monkeypatch):
    engine = dbmod.configure("sqlite://")
    from app import models  # noqa: F401

    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    for name, value in dict(
        database_url="sqlite://",
        slot_minutes=30,
        booking_days_ahead=14,
        min_lead_minutes=60,
        cancel_min_hours=3,
        session_timeout_minutes=30,
        human_handoff_hours=12,
        admin_phones_raw="573009990000",
        whatsapp_token="",
        whatsapp_phone_number_id="",
        whatsapp_app_secret="",
        whatsapp_verify_token="verificame",
        whatsapp_flow_id="",
        whatsapp_flow_mode="published",
    ).items():
        monkeypatch.setattr(settings, name, value)
    yield


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def spa(db):
    """Dos servicios y dos trabajadoras. Ana: lun-vie 9-13 y 14-18. Bea: lun-vie 9-12, no hace acrílicas."""
    mani = Service(name="Manicure", duration_min=60, price=40000)
    acri = Service(name="Acrílicas", duration_min=120, price=90000)
    ana = Staff(name="Ana", phone=ANA_PHONE)
    bea = Staff(name="Bea", phone=BEA_PHONE)
    ana.services = [mani, acri]
    bea.services = [mani]
    for d in range(5):
        ana.hours += [WorkingHours(weekday=d, start=time(9), end=time(13)),
                      WorkingHours(weekday=d, start=time(14), end=time(18))]
        bea.hours.append(WorkingHours(weekday=d, start=time(9), end=time(12)))
    db.add_all([mani, acri, ana, bea])
    db.commit()
    return {"mani": mani, "acri": acri, "ana": ana, "bea": bea}
