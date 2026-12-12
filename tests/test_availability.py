from datetime import date, datetime, time, timedelta

import pytest

from app.availability import available_days, available_slots, pick_staff
from app.booking import BookingError, book_manual, book_slot, cancel_appointment, get_or_create_client
from app.models import CANCELADA, TimeOff, WorkingHours

from tests.conftest import NOW

MON = date(2025, 12, 15)
TUE = date(2025, 12, 16)


def starts(slots):
    return [s.start.strftime("%H:%M") for s in slots]


def test_slots_respect_hours_and_lead_time(db, spa):
    # Bea trabaja 9-12; manicure 60 min; ahora son las 8:00 y se exige 1 h de anticipación
    slots = available_slots(db, spa["mani"].id, MON, spa["bea"].id, now=NOW)
    assert starts(slots) == ["09:00", "09:30", "10:00", "10:30", "11:00"]

    later = NOW.replace(hour=9, minute=45)
    assert starts(available_slots(db, spa["mani"].id, MON, spa["bea"].id, now=later)) == ["11:00"]


def test_service_does_not_cross_lunch_break(db, spa):
    # Ana: 9-13 y 14-18, acrílicas 2 h -> la última de la mañana es 11:00, de la tarde 16:00
    got = starts(available_slots(db, spa["acri"].id, TUE, spa["ana"].id, now=NOW))
    assert "11:00" in got and "11:30" not in got and "12:00" not in got
    assert got[-1] == "16:00"


def test_contiguous_blocks_are_merged(db, spa):
    ana = spa["ana"]
    ana.hours = [WorkingHours(weekday=1, start=time(9), end=time(13)),
                 WorkingHours(weekday=1, start=time(13), end=time(18))]
    db.commit()
    assert "12:00" in starts(available_slots(db, spa["acri"].id, TUE, ana.id, now=NOW))


def test_appointments_and_time_off_block_slots(db, spa):
    client = get_or_create_client(db, "573001112233", "María")
    book_slot(db, client, spa["mani"].id, datetime(2025, 12, 16, 10, 0), spa["bea"].id, now=NOW)
    db.add(TimeOff(staff_id=spa["bea"].id, start=datetime(2025, 12, 16, 9, 0),
                   end=datetime(2025, 12, 16, 9, 30), reason="Médico"))
    db.commit()
    # Bea 9-12: 9:00 bloqueado (médico), 9:30 choca con la cita de 10, 10:00/10:30 ocupados -> queda 11:00
    assert starts(available_slots(db, spa["mani"].id, TUE, spa["bea"].id, now=NOW)) == ["11:00"]


def test_cancelled_appointment_frees_slot(db, spa):
    client = get_or_create_client(db, "573001112233", "María")
    appt = book_slot(db, client, spa["mani"].id, datetime(2025, 12, 16, 9, 0), spa["bea"].id, now=NOW)
    assert "09:00" not in starts(available_slots(db, spa["mani"].id, TUE, spa["bea"].id, now=NOW))
    cancel_appointment(db, appt, now=NOW)
    assert appt.status == CANCELADA
    assert "09:00" in starts(available_slots(db, spa["mani"].id, TUE, spa["bea"].id, now=NOW))


def test_any_staff_unions_and_balances_load(db, spa):
    slots = available_slots(db, spa["mani"].id, TUE, None, now=NOW)
    nine = next(s for s in slots if s.start.hour == 9 and s.start.minute == 0)
    assert set(nine.staff_ids) == {spa["ana"].id, spa["bea"].id}
    assert "17:00" in starts(slots)  # solo Ana trabaja tarde

    c1 = get_or_create_client(db, "573000000001", "Uno")
    c2 = get_or_create_client(db, "573000000002", "Dos")
    a1 = book_slot(db, c1, spa["mani"].id, datetime(2025, 12, 16, 9, 0), None, now=NOW)
    a2 = book_slot(db, c2, spa["mani"].id, datetime(2025, 12, 16, 9, 0), None, now=NOW)
    assert {a1.staff_id, a2.staff_id} == {spa["ana"].id, spa["bea"].id}  # se reparten
    with pytest.raises(BookingError):  # ya no queda nadie a las 9
        book_slot(db, c1, spa["mani"].id, datetime(2025, 12, 16, 9, 0), None, now=NOW)


def test_pick_staff_prefers_less_busy(db, spa):
    client = get_or_create_client(db, "573001112233", "María")
    book_slot(db, client, spa["mani"].id, datetime(2025, 12, 16, 14, 0), spa["ana"].id, now=NOW)
    assert pick_staff(db, (spa["ana"].id, spa["bea"].id), TUE) == spa["bea"].id


def test_days_skip_weekend_and_limit_window(db, spa):
    days = [d for d, _ in available_days(db, spa["mani"].id, None, now=NOW)]
    assert all(d.weekday() < 5 for d in days)
    assert days[0] == MON and max(days) <= MON + timedelta(days=14)


def test_manual_booking_conflicts(db, spa):
    client = get_or_create_client(db, "573001112233", "María")
    start = datetime(2025, 12, 16, 19, 0)  # fuera de horario
    with pytest.raises(BookingError, match="fuera del horario"):
        book_manual(db, client, spa["mani"].id, spa["ana"].id, start)
    appt = book_manual(db, client, spa["mani"].id, spa["ana"].id, start, force=True)
    assert appt.source == "admin"
    with pytest.raises(BookingError, match="Se cruza"):  # un cruce nunca se puede forzar
        book_manual(db, client, spa["mani"].id, spa["ana"].id, start + timedelta(minutes=30), force=True)


def test_client_cannot_cancel_too_late(db, spa):
    client = get_or_create_client(db, "573001112233", "María")
    appt = book_slot(db, client, spa["mani"].id, datetime(2025, 12, 15, 10, 0), spa["bea"].id, now=NOW)
    with pytest.raises(BookingError, match="3 horas"):
        cancel_appointment(db, appt, by_client=True, now=NOW)
    cancel_appointment(db, appt, by_client=False, now=NOW)  # el panel sí puede
