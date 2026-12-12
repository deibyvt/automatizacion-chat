from datetime import datetime, timedelta

from sqlalchemy import select

from app.bot.engine import clean_name, paginate, process_incoming
from app.bot.messages import Incoming, Option
from app.models import CANCELADA, CONFIRMADA, Appointment, Client, Conversation, Message

from tests.conftest import NOW

PHONE = "573001112233"


class Chat:
    """Simula una clienta escribiendo al bot."""

    def __init__(self, db, phone=PHONE, profile=None, now=NOW):
        self.db, self.phone, self.profile, self.now = db, phone, profile, now
        self.last = []

    def say(self, text="", option_id=None, minutes=1):
        self.now += timedelta(minutes=minutes)
        self.last = process_incoming(
            self.db, Incoming(phone=self.phone, text=text, option_id=option_id, name=self.profile), now=self.now
        )
        return self.last

    def tap(self, title_part):
        """Toca la opción con ese título exacto o, si no hay, la primera que lo contenga."""
        options = [o for r in self.last for o in r.options]
        opt = next((o for o in options if o.title == title_part), None) or next(
            o for o in options if title_part in o.title
        )
        return self.say(opt.title, option_id=opt.id)

    @property
    def text(self):
        return "\n".join(r.text for r in self.last)

    @property
    def titles(self):
        return [o.title for r in self.last for o in r.options]


def test_new_client_registers_name_and_books(db, spa):
    chat = Chat(db, profile="Mari")
    chat.say("Hola")
    assert "cómo te llamas" in chat.text
    assert chat.titles == ["Soy Mari"]

    chat.say("me llamo maría josé")
    assert "Mucho gusto, María" in chat.text
    assert db.scalar(select(Client)).name == "María José"

    chat.tap("Agendar")
    assert "Manicure" in chat.titles and "Acrílicas" in chat.titles
    chat.tap("Manicure")
    assert chat.titles == ["✨ Sin preferencia", "Ana", "Bea"]
    chat.tap("Bea")
    assert chat.titles[0].startswith("Hoy")
    chat.tap("Mañana")
    assert "9:00 am" in chat.titles
    chat.tap("10:00 am")
    assert "Revisa tu cita" in chat.text and "Bea" in chat.text
    chat.tap("Confirmar")
    assert "quedó agendada" in chat.text

    appt = db.scalar(select(Appointment))
    assert appt.start == datetime(2025, 12, 16, 10, 0)
    assert appt.staff.name == "Bea" and appt.status == CONFIRMADA
    assert db.get(Conversation, PHONE).state == "inicio"


def test_booking_by_typing_numbers_and_times(db, spa):
    chat = Chat(db)
    chat.say("hola")
    chat.say("Sofía")
    chat.say("1")  # Agendar cita
    chat.say("acrilicas")  # solo Ana las hace -> salta directo a los días
    assert "¿Qué día" in chat.text
    chat.say("2")  # mañana
    chat.say("2pm")
    assert "2:00 pm" in chat.text
    chat.say("si")
    appt = db.scalar(select(Appointment))
    assert appt.start == datetime(2025, 12, 16, 14, 0) and appt.staff.name == "Ana"


def test_slot_taken_meanwhile_offers_other_times(db, spa):
    from app.booking import book_slot, get_or_create_client

    chat = Chat(db)
    chat.say("hola")
    chat.say("Sofía")
    chat.tap("Agendar")
    chat.tap("Manicure")
    chat.tap("Bea")
    chat.tap("Mañana")
    chat.tap("9:00 am")
    other = get_or_create_client(db, "573009999999", "Otra")
    book_slot(db, other, spa["mani"].id, datetime(2025, 12, 16, 9, 0), spa["bea"].id, now=NOW)
    chat.tap("Confirmar")
    assert "se acaba de ocupar" in chat.text
    assert "9:00 am" not in chat.titles


def test_my_appointments_and_cancel(db, spa):
    chat = Chat(db)
    chat.say("hola")
    chat.say("Sofía")
    chat.tap("Agendar")
    chat.tap("Manicure")
    chat.tap("Ana")
    chat.tap("Mañana")
    assert "3:00 pm" not in chat.titles  # está en la segunda página
    chat.tap("Ver más")
    chat.tap("3:00 pm")
    chat.tap("Confirmar")

    chat.say("menu")
    chat.tap("Mis citas")
    assert "Mar 16 dic, 3:00 pm" in chat.text

    chat.tap("Cancelar una")
    chat.tap("Mar 16 dic 3:00 pm")
    assert "Segura" in chat.text
    chat.say("si")
    assert "fue cancelada" in chat.text
    assert db.scalar(select(Appointment)).status == CANCELADA


def test_cannot_cancel_close_to_appointment(db, spa):
    chat = Chat(db)
    chat.say("hola")
    chat.say("Sofía")
    chat.tap("Agendar")
    chat.tap("Manicure")
    chat.tap("Ana")
    chat.tap("Hoy")
    chat.tap("10:00 am")
    chat.tap("Confirmar")
    chat.say("menu")
    chat.tap("Cancelar una cita")
    chat.tap("10:00 am")
    assert "menos de 3 horas" in chat.text
    assert "🙋 Hablar con alguien" in chat.titles


def test_human_handoff_pauses_bot(db, spa):
    chat = Chat(db)
    chat.say("hola")
    chat.say("Sofía")
    chat.tap("Hablar con alguien")
    assert "en breve alguien te responde" in chat.text
    assert chat.say("¿tienen diseños de navidad?") == []  # el bot no responde
    assert db.scalars(select(Message).where(Message.direction == "in")).all()[-1].text.startswith("¿tienen")

    chat.say("menu")  # la clienta puede volver al bot
    assert "Agendar cita" in " ".join(chat.titles)


def test_handoff_expires(db, spa):
    chat = Chat(db)
    chat.say("hola")
    chat.say("Sofía")
    chat.tap("Hablar con alguien")
    chat.say("hola de nuevo", minutes=13 * 60)
    assert chat.last and "Agendar cita" in " ".join(chat.titles)


def test_unknown_answer_repeats_options(db, spa):
    chat = Chat(db)
    chat.say("hola")
    chat.say("Sofía")
    chat.tap("Agendar")
    chat.say("quiero algo bonito")
    assert "No te entendí" in chat.text
    assert "Manicure" in chat.titles


def test_session_timeout_returns_to_menu(db, spa):
    chat = Chat(db)
    chat.say("hola")
    chat.say("Sofía")
    chat.tap("Agendar")
    chat.say("1", minutes=45)
    assert "En qué te puedo ayudar" in chat.text


def test_non_text_message(db, spa):
    chat = Chat(db)
    chat.say("")
    assert "solo puedo leer mensajes de texto" in chat.text


def test_services_and_info(db, spa):
    chat = Chat(db)
    chat.say("hola")
    chat.say("Sofía")
    chat.tap("Servicios")
    assert "$40.000" in chat.text and "Acrílicas" in chat.text
    chat.tap("Agendar")
    assert "¿Qué servicio" in chat.text


def test_clean_name():
    assert clean_name("hola, soy laura!!") == "Laura"
    assert clean_name("MARÍA fernanda") == "María Fernanda"
    assert clean_name("hola") is None
    assert clean_name("quiero una cita") is None
    assert clean_name("123") is None


def test_paginate_keeps_fixed_options():
    opts = [Option(f"o{i}", f"Opción {i}") for i in range(20)]
    extra = [Option("x", "Otro día")]
    page0, p = paginate(opts, 0, extra)
    assert len(page0) == 10 and page0[-1].id == "x" and page0[-2].id == "__mas"
    page2, p = paginate(opts, 2, extra)
    assert p == 2 and page2[-2].title.startswith("⬅️")
    assert paginate(opts[:5], 0, extra)[0] == opts[:5] + extra
