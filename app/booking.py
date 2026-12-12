"""Operaciones sobre citas y clientes (las usan el bot de clientas y el del equipo)."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.availability import available_slots, conflicts, pick_staff
from app.config import now_local, settings
from app.models import CANCELADA, CONFIRMADA, Appointment, Client, Service

# Evita que dos personas tomen el mismo horario al mismo tiempo.
# Suficiente mientras la app corra en un solo proceso (lo normal para un spa).
_booking_lock = threading.Lock()


class BookingError(Exception):
    """Error de negocio con un mensaje apto para mostrar en el chat."""


def normalize_phone(phone: str) -> str:
    return "".join(ch for ch in phone if ch.isdigit())


def parse_co_phone(text: str) -> str | None:
    """Celular escrito por una persona -> formato WhatsApp. '300 123 4567' -> '573001234567'."""
    digits = normalize_phone(text or "")
    if len(digits) == 10 and digits.startswith("3"):
        digits = "57" + digits
    return digits if 11 <= len(digits) <= 15 else None


def get_or_create_client(db: Session, phone: str, name: str | None = None) -> Client:
    phone = normalize_phone(phone)
    client = db.scalar(select(Client).where(Client.phone == phone))
    if client is None:
        client = Client(phone=phone, name=name or None)
        db.add(client)
        db.flush()
    elif name and not client.name:
        client.name = name
    return client


def book_slot(
    db: Session,
    client: Client,
    service_id: int,
    start: datetime,
    staff_id: int | None = None,
    now: datetime | None = None,
    source: str = "whatsapp",
    lead_minutes: int | None = None,
) -> Appointment:
    """Agenda en un horario ofrecido por el bot. staff_id=None = sin preferencia."""
    with _booking_lock:
        slots = available_slots(db, service_id, start.date(), staff_id, now, lead_minutes)
        slot = next(
            (s for s in slots if s.start == start),
            None,
        )
        if slot is None:
            raise BookingError("Ese horario ya no está disponible.")
        service = db.get(Service, service_id)
        appt = Appointment(
            client_id=client.id,
            staff_id=staff_id or pick_staff(db, slot.staff_ids, start.date()),
            service_id=service_id,
            start=start,
            end=start + timedelta(minutes=service.duration_min),
            status=CONFIRMADA,
            source=source,
        )
        db.add(appt)
        db.commit()
        return appt


def book_manual(
    db: Session,
    client: Client,
    service_id: int,
    staff_id: int,
    start: datetime,
    force: bool = False,
    notes: str | None = None,
) -> Appointment:
    """Agenda a mano saltándose la lógica de horarios ofrecidos (hoy solo en pruebas). `force` permite saltarse horario/bloqueos, nunca un cruce de citas."""
    with _booking_lock:
        service = db.get(Service, service_id)
        if service is None:
            raise BookingError("El servicio no existe.")
        end = start + timedelta(minutes=service.duration_min)
        problems = conflicts(db, staff_id, start, end, service_id=service_id)
        blocking = [msg for kind, msg in problems if kind == "cita" or not force]
        if blocking:
            raise BookingError(" · ".join(blocking))
        appt = Appointment(
            client_id=client.id,
            staff_id=staff_id,
            service_id=service_id,
            start=start,
            end=end,
            status=CONFIRMADA,
            source="admin",
            notes=notes or None,
        )
        db.add(appt)
        db.commit()
        return appt


def can_client_cancel(appt: Appointment, now: datetime | None = None) -> bool:
    now = now or now_local()
    return appt.start - now >= timedelta(hours=settings.cancel_min_hours)


def cancel_appointment(
    db: Session, appt: Appointment, by_client: bool = True, now: datetime | None = None
) -> None:
    now = now or now_local()
    if appt.status != CONFIRMADA:
        raise BookingError("Esta cita ya no está activa.")
    if by_client and not can_client_cancel(appt, now):
        raise BookingError(
            f"Las citas se pueden cancelar hasta {settings.cancel_min_hours} horas antes."
        )
    appt.status = CANCELADA
    appt.cancelled_at = now
    db.commit()


def upcoming_for_client(db: Session, client_id: int, now: datetime | None = None) -> list[Appointment]:
    now = now or now_local()
    return list(
        db.scalars(
            select(Appointment)
            .where(
                Appointment.client_id == client_id,
                Appointment.status == CONFIRMADA,
                Appointment.start >= now,
            )
            .order_by(Appointment.start)
        )
    )
