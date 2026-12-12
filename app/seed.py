"""Carga datos de ejemplo (servicios y trabajadoras) si la base está vacía.

    python -m app.seed

Después se edita todo desde el panel (/admin).
"""

from __future__ import annotations

from datetime import time

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import init_db, session_scope
from app.models import Service, Staff, WorkingHours

SERVICIOS = [
    # nombre, minutos, precio, descripción
    ("Manicure tradicional", 45, 25000, "Limpieza, corte, limado y esmalte tradicional"),
    ("Manicure semipermanente", 60, 45000, "Esmalte en gel que dura 2-3 semanas"),
    ("Pedicure tradicional", 60, 35000, None),
    ("Pedicure semipermanente", 75, 50000, None),
    ("Uñas acrílicas", 120, 90000, "Incluye diseño sencillo"),
    ("Retiro de semipermanente", 30, 15000, None),
]

# nombre, servicios que NO hace, horario
LUN_VIE = [(d, time(9), time(13)) for d in range(5)] + [(d, time(14), time(19)) for d in range(5)]
SABADO = [(5, time(9), time(15))]
TRABAJADORAS = [
    ("Ana", set(), LUN_VIE + SABADO),
    ("Carolina", set(), LUN_VIE),
    ("Laura", {"Uñas acrílicas"}, [(d, time(10), time(18)) for d in range(1, 6)]),
]


def seed(db: Session) -> bool:
    if db.scalar(select(func.count()).select_from(Service)):
        return False
    services = [Service(name=n, duration_min=m, price=p, description=d) for n, m, p, d in SERVICIOS]
    db.add_all(services)
    for name, skip, hours in TRABAJADORAS:
        staff = Staff(name=name, active=True)
        staff.services = [s for s in services if s.name not in skip]
        staff.hours = [WorkingHours(weekday=d, start=a, end=b) for d, a, b in hours]
        db.add(staff)
    return True


if __name__ == "__main__":
    init_db()
    with session_scope() as db:
        created = seed(db)
    print("✅ Datos de ejemplo cargados." if created else "La base ya tenía servicios; no se cambió nada.")
