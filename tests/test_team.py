from datetime import datetime, time

from sqlalchemy import select

from app.availability import available_slots
from app.booking import book_slot, get_or_create_client
from app.bot.team import parse_schedule
from app.models import COMPLETADA, Appointment, Client, Conversation, Service, Staff, TimeOff

from tests.conftest import ANA_PHONE, BEA_PHONE, NOW, OWNER
from tests.test_bot import Chat

CLIENT = "573001112233"


def replies_to(chat, phone):
    return [r for r in chat.last if r.to == phone]


def test_worker_and_owner_menus(db, spa):
    ana = Chat(db, ANA_PHONE)
    ana.say("hola")
    assert "Hola, Ana" in ana.text and "equipo" in ana.text
    assert "📋 Agenda de hoy" in ana.titles
    assert not any("Clientas" in t for t in ana.titles)
    assert db.scalar(select(Client).where(Client.phone == ANA_PHONE)) is None  # no se registra como clienta

    owner = Chat(db, OWNER)
    owner.say("hola")
    assert "administración" in owner.text
    assert len(owner.titles) == 10 and "👥 Equipo y horarios" in owner.titles


def test_client_booking_notifies_worker(db, spa):
    chat = Chat(db, CLIENT)
    chat.say("hola")
    chat.say("Sofía")
    chat.tap("Agendar")
    chat.tap("Manicure")
    chat.tap("Bea")
    chat.tap("Mañana")
    chat.tap("10:00 am")
    chat.tap("Confirmar")
    [notice] = replies_to(chat, BEA_PHONE)
    assert "Nueva cita" in notice.text and "Sofía" in notice.text


def test_agenda_worker_sees_own_owner_sees_all(db, spa):
    c = get_or_create_client(db, CLIENT, "Sofía")
    book_slot(db, c, spa["mani"].id, datetime(2025, 12, 15, 10, 0), spa["ana"].id, now=NOW)
    book_slot(db, c, spa["mani"].id, datetime(2025, 12, 15, 11, 0), spa["bea"].id, now=NOW)

    ana = Chat(db, ANA_PHONE)
    ana.say("hola")
    ana.tap("Agenda de hoy")
    assert "10:00 am–11:00 am" in ana.text and "11:00 am–12:00 pm" not in ana.text  # la de Bea no

    owner = Chat(db, OWNER)
    owner.say("hola")
    owner.tap("Agenda de hoy")
    assert "*Ana*" in owner.text and "*Bea*" in owner.text and "11:00 am" in owner.text
    assert "$80.000" in owner.text


def test_worker_books_walk_in_client(db, spa):
    ana = Chat(db, ANA_PHONE)
    ana.say("hola")
    ana.tap("Agendar a una clienta")
    ana.say("300 555 1234")
    assert "clienta nueva" in ana.text
    ana.say("Lucía")
    assert "para *Lucía*" in ana.text
    ana.tap("Manicure")  # Ana lo hace: no pregunta con quién
    ana.tap("Hoy")
    assert "9:00 am" in ana.titles  # sin la hora de anticipación que tienen las clientas
    ana.tap("9:00 am")
    assert "Cita para *Lucía*" in ana.text
    ana.tap("Confirmar")
    assert "Cita agendada" in ana.text
    appt = db.scalar(select(Appointment))
    assert (appt.client.phone, appt.client.name, appt.staff.name, appt.source) == ("573005551234", "Lucía", "Ana", "equipo")


def test_worker_blocks_and_unblocks(db, spa):
    tue = datetime(2025, 12, 16).date()
    ana = Chat(db, ANA_PHONE)
    ana.say("hola")
    ana.tap("Bloquear horario")
    ana.tap("Mañana")
    assert "2:00 pm" not in ana.titles  # la tarde está en la segunda página
    ana.tap("Ver más")
    ana.tap("2:00 pm")
    ana.tap("1 h · hasta 3:00 pm")
    assert "2:00 pm – 3:00 pm" in ana.text
    ana.tap("Bloquear")
    off = db.scalar(select(TimeOff))
    assert (off.start, off.end) == (datetime(2025, 12, 16, 14), datetime(2025, 12, 16, 15))
    starts = [s.start.time() for s in available_slots(db, spa["mani"].id, tue, spa["ana"].id, now=NOW)]
    assert time(14) not in starts and time(15) in starts

    ana.say("menu")
    ana.tap("Ver/quitar bloqueos")
    ana.tap("Mar 16 dic 2:00 pm")
    ana.tap("Quitar bloqueo")
    assert db.scalar(select(TimeOff)) is None


def test_owner_blocks_whole_day_and_notifies(db, spa):
    owner = Chat(db, OWNER)
    owner.say("hola")
    owner.tap("Bloquear horario")
    owner.tap("Bea")
    owner.tap("Mañana")
    owner.tap("Todo el día")
    owner.tap("Bloquear")
    assert "todo el día" in owner.text
    assert replies_to(owner, BEA_PHONE)
    assert not available_slots(db, spa["mani"].id, datetime(2025, 12, 16).date(), spa["bea"].id, now=NOW)


def test_mark_attendance(db, spa):
    c = get_or_create_client(db, CLIENT, "Sofía")
    appt = book_slot(db, c, spa["mani"].id, datetime(2025, 12, 15, 10, 0), spa["ana"].id, now=NOW)
    ana = Chat(db, ANA_PHONE)
    ana.say("hola")
    ana.tap("Marcar asistencia")
    ana.tap("10:00 am Sofía")
    ana.tap("Atendida")
    db.refresh(appt)
    assert appt.status == COMPLETADA


def test_owner_chats_with_waiting_client(db, spa):
    client = Chat(db, CLIENT)
    client.say("hola")
    client.say("Sofía")
    client.tap("Hablar con alguien")
    assert replies_to(client, OWNER)

    owner = Chat(db, OWNER)
    owner.say("hola")
    owner.tap("Clientas esperando (1)")
    owner.tap("Sofía")
    assert "Chat con *Sofía*" in owner.text
    owner.say("Hola Sofía, sí tenemos diseños de navidad 🎄")
    [relay] = owner.last
    assert relay.to == CLIENT and "navidad" in relay.text

    client.say("¡genial! ¿cuánto cuesta?")
    [forward] = client.last
    assert forward.to == OWNER and "genial" in forward.text

    owner.say("terminar")
    assert replies_to(owner, CLIENT)
    assert db.get(Conversation, CLIENT).state == "inicio"
    client.say("menu")
    assert "Agendar cita" in " ".join(client.titles)


def test_owner_edits_services(db, spa):
    owner = Chat(db, OWNER)
    owner.say("hola")
    owner.tap("Servicios y precios")
    owner.tap("Manicure")
    owner.tap("Cambiar precio")
    owner.say("$50.000")
    assert db.get(Service, spa["mani"].id).price == 50000

    owner.tap("Servicios y precios")
    owner.tap("Nuevo servicio")
    owner.say("Spa de manos")
    owner.say("40")
    owner.say("30000")
    new = db.scalar(select(Service).where(Service.name == "Spa de manos"))
    assert (new.duration_min, new.price) == (40, 30000)
    assert {s.name for s in new.staff} == {"Ana", "Bea"}


def test_owner_adds_worker_who_then_gets_team_menu(db, spa):
    owner = Chat(db, OWNER)
    owner.say("hola")
    owner.tap("Equipo y horarios")
    owner.tap("Agregar trabajadora")
    owner.say("carla")
    owner.say("301 222 3344")
    owner.say("no sé")  # horario inválido
    assert "No entendí el horario" in owner.text
    owner.say("lun-vie 9-13 y 14-19, sáb 9-15")
    carla = db.scalar(select(Staff).where(Staff.name == "Carla"))
    assert carla.phone == "573012223344" and len(carla.hours) == 11

    carla_chat = Chat(db, "573012223344")
    carla_chat.say("hola")
    assert "Hola, Carla" in carla_chat.text and "📋 Agenda de hoy" in carla_chat.titles


def test_owner_toggles_worker_service(db, spa):
    owner = Chat(db, OWNER)
    owner.say("hola")
    owner.tap("Equipo y horarios")
    owner.tap("Bea")
    owner.tap("Servicios que hace")
    owner.tap("Acrílicas")  # Bea no las hacía: se las pone
    assert "✅ Acrílicas" in owner.titles
    owner.tap("Listo")
    assert {s.name for s in db.get(Staff, spa["bea"].id).services} == {"Manicure", "Acrílicas"}


def test_deactivated_worker_is_treated_as_client(db, spa):
    spa["bea"].active = False
    db.commit()
    bea = Chat(db, BEA_PHONE)
    bea.say("hola")
    assert "cómo te llamas" in bea.text


def test_parse_schedule():
    got = parse_schedule("lun-vie 9-13 y 14-19, sáb 9-15")
    assert (0, time(9), time(13)) in got and (4, time(14), time(19)) in got and (5, time(9), time(15)) in got
    assert len(got) == 11
    assert parse_schedule("lunes a viernes 8am-5pm") == [(d, time(8), time(17)) for d in range(5)]
    assert parse_schedule("mar, jue 2-7") == [(1, time(14), time(19)), (3, time(14), time(19))]
    assert parse_schedule("sab 9:30-1") == [(5, time(9, 30), time(13))]
    assert parse_schedule("no sé") is None
    assert parse_schedule("9-13") is None  # faltan los días
