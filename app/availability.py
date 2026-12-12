"""Cálculo de disponibilidad.

Una trabajadora está libre para un servicio a una hora `t` si:
  * trabaja ese día y [t, t + duración] cabe dentro de uno de sus bloques de horario,
  * no tiene otra cita (no cancelada) que se cruce,
  * no tiene un bloqueo (vacaciones, permiso...) que se cruce,
  * `t` respeta la anticipación mínima (MIN_LEAD_MINUTES).

Los horarios se ofrecen cada SLOT_MINUTES a partir del inicio de cada bloque.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import now_local, settings
from app.formatting import hora
from app.models import CANCELADA, Appointment, Service, Staff, TimeOff

Interval = tuple[datetime, datetime]


@dataclass(frozen=True)
class Slot:
    start: datetime
    staff_ids: tuple[int, ...]  # trabajadoras libres a esa hora


def _day_bounds(day: date) -> Interval:
    start = datetime.combine(day, time.min)
    return start, start + timedelta(days=1)


def _overlaps(start: datetime, end: datetime, intervals: list[Interval]) -> bool:
    return any(start < b and end > a for a, b in intervals)


def work_blocks(staff: Staff, day: date) -> list[Interval]:
    """Bloques de trabajo del día, unidos si se tocan (9-13 + 13-19 = 9-19)."""
    blocks = sorted(
        (datetime.combine(day, h.start), datetime.combine(day, h.end))
        for h in staff.hours
        if h.weekday == day.weekday() and h.end > h.start
    )
    merged: list[list[datetime]] = []
    for a, b in blocks:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(a, b) for a, b in merged]


def busy_intervals(
    db: Session, staff_id: int, start: datetime, end: datetime, exclude_appointment_id: int | None = None
) -> list[Interval]:
    q = select(Appointment.start, Appointment.end).where(
        Appointment.staff_id == staff_id,
        Appointment.status != CANCELADA,
        Appointment.start < end,
        Appointment.end > start,
    )
    if exclude_appointment_id:
        q = q.where(Appointment.id != exclude_appointment_id)
    offs = select(TimeOff.start, TimeOff.end).where(
        TimeOff.staff_id == staff_id, TimeOff.start < end, TimeOff.end > start
    )
    return [(a, b) for a, b in db.execute(q).all()] + [(a, b) for a, b in db.execute(offs).all()]


def staff_for_service(db: Session, service_id: int) -> list[Staff]:
    service = db.get(Service, service_id)
    if not service or not service.active:
        return []
    return sorted((s for s in service.staff if s.active), key=lambda s: s.name.lower())


def free_starts(
    db: Session, staff: Staff, duration_min: int, day: date, now: datetime, lead_minutes: int | None = None
) -> list[datetime]:
    blocks = work_blocks(staff, day)
    if not blocks:
        return []
    busy = busy_intervals(db, staff.id, *_day_bounds(day))
    lead = settings.min_lead_minutes if lead_minutes is None else lead_minutes
    earliest = now + timedelta(minutes=lead)
    duration = timedelta(minutes=duration_min)
    step = timedelta(minutes=settings.slot_minutes)

    starts: set[datetime] = set()
    for block_start, block_end in blocks:
        t = block_start
        while t + duration <= block_end:
            if t >= earliest and not _overlaps(t, t + duration, busy):
                starts.add(t)
            t += step
    return sorted(starts)


def available_slots(
    db: Session,
    service_id: int,
    day: date,
    staff_id: int | None = None,
    now: datetime | None = None,
    lead_minutes: int | None = None,
) -> list[Slot]:
    """Horarios libres de un día. Con staff_id=None junta los de todas las trabajadoras.

    lead_minutes: anticipación mínima (None = MIN_LEAD_MINUTES; el equipo usa 0).
    """
    now = now or now_local()
    service = db.get(Service, service_id)
    if not service or not service.active:
        return []
    if day < now.date() or day > now.date() + timedelta(days=settings.booking_days_ahead):
        return []

    candidates = staff_for_service(db, service_id)
    if staff_id:
        candidates = [s for s in candidates if s.id == staff_id]

    by_time: dict[datetime, list[int]] = defaultdict(list)
    for staff in candidates:
        for t in free_starts(db, staff, service.duration_min, day, now, lead_minutes):
            by_time[t].append(staff.id)
    return [Slot(t, tuple(ids)) for t, ids in sorted(by_time.items())]


def available_days(
    db: Session,
    service_id: int,
    staff_id: int | None = None,
    now: datetime | None = None,
    lead_minutes: int | None = None,
) -> list[tuple[date, int]]:
    """Días con disponibilidad en la ventana de agenda: [(día, cantidad de horarios)]."""
    now = now or now_local()
    days = []
    for i in range(settings.booking_days_ahead + 1):
        day = now.date() + timedelta(days=i)
        n = len(available_slots(db, service_id, day, staff_id, now, lead_minutes))
        if n:
            days.append((day, n))
    return days


def pick_staff(db: Session, staff_ids: tuple[int, ...] | list[int], day: date) -> int:
    """Si la clienta no tiene preferencia, asigna a la que tenga menos citas ese día."""
    start, end = _day_bounds(day)
    counts = dict(
        db.execute(
            select(Appointment.staff_id, func.count())
            .where(
                Appointment.staff_id.in_(staff_ids),
                Appointment.status != CANCELADA,
                Appointment.start >= start,
                Appointment.start < end,
            )
            .group_by(Appointment.staff_id)
        ).all()
    )
    return min(staff_ids, key=lambda sid: (counts.get(sid, 0), sid))


def conflicts(
    db: Session,
    staff_id: int,
    start: datetime,
    end: datetime,
    service_id: int | None = None,
    exclude_appointment_id: int | None = None,
) -> list[tuple[str, str]]:
    """Problemas para agendar manualmente. Devuelve [(tipo, mensaje)].

    tipo "cita" es bloqueante; "horario", "bloqueo" y "servicio" se pueden forzar.
    """
    staff = db.get(Staff, staff_id)
    if staff is None:
        return [("cita", "La trabajadora no existe")]
    problems: list[tuple[str, str]] = []

    if not any(a <= start and end <= b for a, b in work_blocks(staff, start.date())):
        problems.append(("horario", f"Está fuera del horario de {staff.name}"))

    if service_id and service_id not in {s.id for s in staff.services}:
        problems.append(("servicio", f"{staff.name} no tiene asignado este servicio"))

    q = select(Appointment).where(
        Appointment.staff_id == staff_id,
        Appointment.status != CANCELADA,
        Appointment.start < end,
        Appointment.end > start,
    )
    if exclude_appointment_id:
        q = q.where(Appointment.id != exclude_appointment_id)
    for appt in db.scalars(q):
        problems.append(
            ("cita", f"Se cruza con la cita de {appt.client.name or appt.client.phone} "
                     f"({hora(appt.start)} - {hora(appt.end)})")
        )

    for off in db.scalars(
        select(TimeOff).where(TimeOff.staff_id == staff_id, TimeOff.start < end, TimeOff.end > start)
    ):
        problems.append(("bloqueo", f"{staff.name} tiene un bloqueo: {off.reason or 'sin motivo'}"))

    return problems
