"""Motor de conversación del bot: una máquina de estados sencilla y sin costos de IA.

Estados:
  inicio            -> el próximo mensaje muestra el menú
  pedir_nombre      -> esperando el nombre de una clienta nueva
  menu              -> menú principal (o botones rápidos que llevan a acciones del menú)
  elegir_servicio -> elegir_trabajadora -> elegir_dia -> elegir_hora -> confirmar
  cancelar_elegir -> cancelar_confirmar
  humano            -> el bot no responde (atiende una persona) hasta HUMAN_HANDOFF_HOURS o "menu"
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import availability, flows
from app.booking import (
    BookingError,
    book_slot,
    can_client_cancel,
    cancel_appointment,
    get_or_create_client,
    normalize_phone,
    upcoming_for_client,
)
from app.bot.messages import Incoming, Option, Reply
from app.channels.whatsapp import FLOW_DONE
from app.config import now_local, settings
from app.formatting import dia_corto, dia_largo, dia_relativo, hora, precio
from app.models import CONFIRMADA, DUENA, Appointment, Client, Conversation, Message, Service, Staff

FOOTER = "Escribe menu para volver al inicio"
MORE = "__mas"
MAX_OPTIONS = 10  # límite de filas de una lista de WhatsApp

GREETINGS = {
    "hola", "holi", "ola", "hey", "buenas", "buenos dias", "buen dia", "buenas tardes",
    "buenas noches", "hola buenas", "hola buenos dias", "hola buenas tardes", "hola buenas noches",
}
MENU_WORDS = {"menu", "inicio", "volver", "salir", "atras", "0"}
YES_WORDS = {"si", "sii", "ok", "okay", "dale", "listo", "claro", "confirmo", "confirmar", "de una", "perfecto"}
NO_WORDS = {"no", "nop", "no gracias", "nel"}
NOT_A_NAME = {
    "quiero", "cita", "agendar", "agenda", "precio", "precios", "informacion", "info", "necesito",
    "horario", "horarios", "para", "menu", "cuanto", "valor", "disponibilidad", "turno",
}
NAME_PREFIXES = ["hola soy", "hola me llamo", "hola mi nombre es", "mi nombre es", "me llamo", "soy", "hola"]

OPT_MENU = Option("menu", "🏠 Menú principal")
OPT_AGENDAR = Option("agendar", "📅 Agendar cita")
OPT_HUMANO = Option("humano", "🙋 Hablar con alguien")
MAIN_MENU = [
    OPT_AGENDAR,
    Option("mis_citas", "🗓️ Mis citas"),
    Option("cancelar", "❌ Cancelar una cita"),
    Option("servicios", "💅 Servicios y precios"),
    Option("info", "📍 Ubicación y horario"),
    OPT_HUMANO,
]
GLOBAL_ACTIONS = {o.id for o in MAIN_MENU} | {"menu"}


# ---------------------------------------------------------------- utilidades de texto


def normalize(text: str | None) -> str:
    """minúsculas, sin tildes ni emojis ni signos: '¡Holá, Buenas!' -> 'hola buenas'"""
    text = unicodedata.normalize("NFKD", (text or "").lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def is_greeting(t: str) -> bool:
    return t in GREETINGS


def clean_name(raw: str | None) -> str | None:
    if not raw:
        return None
    text = re.sub(r"[^\w\s'\-]", " ", raw)
    text = re.sub(r"[\d_]", "", text)
    words = text.split()
    low = [normalize(w) for w in words]
    for prefix in NAME_PREFIXES:
        p = prefix.split()
        if low[: len(p)] == p:
            words, low = words[len(p):], low[len(p):]
            break
    if not words or len(words) > 4 or any(w in NOT_A_NAME for w in low):
        return None
    name = " ".join(w[:1].upper() + w[1:].lower() for w in words)
    if len(name) < 2 or len(name) > 60 or is_greeting(normalize(name)):
        return None
    return name


def first_name(name: str | None) -> str:
    return (name or "").split(" ")[0]


def paginate(options: list[Option], page: int, extra: list[Option]) -> tuple[list[Option], int]:
    """Parte la lista en páginas de máximo 10 filas, con 'Ver más' y opciones fijas al final."""
    if len(options) + len(extra) <= MAX_OPTIONS:
        return options + extra, 0
    per_page = MAX_OPTIONS - 1 - len(extra)
    pages = math.ceil(len(options) / per_page)
    page %= pages
    chunk = options[page * per_page:(page + 1) * per_page]
    label = "➡️ Ver más" if page < pages - 1 else "⬅️ Volver al inicio"
    return chunk + [Option(MORE, label, f"Página {page + 1} de {pages}")] + extra, page


@dataclass
class Screen:
    text: str
    options: list[Option]
    button: str = "Ver opciones"
    extra: list[Option] = field(default_factory=list)  # opciones fijas en todas las páginas


# ---------------------------------------------------------------- motor


class Bot:
    lead_minutes: int | None = None  # anticipación mínima; None = MIN_LEAD_MINUTES
    use_flows = True  # ofrecer el calendario nativo de WhatsApp si está configurado

    def __init__(self, db: Session, now: datetime | None = None):
        self.db = db
        self.now = now or now_local()
        self.channel = "whatsapp"

    # ---------- entrada principal

    def handle(self, inc: Incoming) -> list[Reply]:
        self.channel = inc.channel
        phone = normalize_phone(inc.phone)
        conv = self._conversation(phone)
        client = get_or_create_client(self.db, phone)
        replies = self._route(conv, client, inc)
        conv.updated_at = self.now
        return replies

    def _route(self, conv: Conversation, client: Client, inc: Incoming) -> list[Reply]:
        t = normalize(inc.text)

        if conv.state == "humano":
            if conv.human_until and self.now < conv.human_until and t not in MENU_WORDS:
                return self._forward_to_team(client, inc)  # está atendiendo una persona
            conv.human_until = None
            conv.state = "inicio"

        if not inc.text and not inc.option_id:
            return [Reply("Por ahora solo puedo leer mensajes de texto 🙈\nEscribe *menu* para ver las opciones.")]

        if not client.name:
            if conv.state == "pedir_nombre":
                return self._receive_name(conv, client, inc)
            return [self._ask_name(conv, inc)]

        if inc.option_id == FLOW_DONE:  # terminó el calendario de WhatsApp
            return self._flow_done(conv, client, inc.flow_data or {})

        if inc.option_id in GLOBAL_ACTIONS:  # botón del menú, aunque sea de un mensaje viejo
            return self._action(conv, client, inc.option_id)

        expired = self.now - conv.updated_at > timedelta(minutes=settings.session_timeout_minutes)
        if conv.state in ("inicio", "pedir_nombre") or expired or t in MENU_WORDS or is_greeting(t):
            return [self._menu(conv, client, greet=True)]

        if conv.state == flows.CALENDAR_STATE:  # escribió en vez de abrir el calendario
            return [self._go(conv, client, "elegir_dia", prefix="Te muestro los días en una lista 👇")]

        choice = self._choose(conv, inc)
        if choice in GLOBAL_ACTIONS:
            return self._action(conv, client, choice)
        if choice == MORE:
            conv.data["page"] = conv.data.get("page", 0) + 1
            return [self._show(conv, client, conv.state)]

        handler = getattr(self, f"_on_{conv.state}", None)
        if choice is None or handler is None:
            return [self._repeat(conv, client)]
        return handler(conv, client, choice)

    # ---------- estado y prompts

    def _conversation(self, phone: str) -> Conversation:
        conv = self.db.get(Conversation, phone)
        if conv is None:
            conv = Conversation(phone=phone, state="inicio", data={}, updated_at=self.now)
            self.db.add(conv)
            self.db.flush()
        return conv

    def _prompt(
        self, conv: Conversation, state: str, text: str, options: list[Option], button: str = "Ver opciones"
    ) -> Reply:
        conv.state = state
        conv.data["prompt"] = {
            "text": text,
            "button": button,
            "opts": [[o.id, o.title, o.description] for o in options],
        }
        return Reply(text=text, options=options, button=button, footer=FOOTER if options else None)

    def _show(self, conv: Conversation, client: Client, state: str, prefix: str | None = None) -> Reply:
        screen: Screen = getattr(self, f"_screen_{state}")(conv, client)
        options, page = paginate(screen.options, conv.data.get("page", 0), screen.extra)
        conv.data["page"] = page
        text = f"{prefix}\n\n{screen.text}" if prefix else screen.text
        return self._prompt(conv, state, text, options, screen.button)

    def _go(self, conv: Conversation, client: Client, state: str, prefix: str | None = None) -> Reply:
        conv.data["page"] = 0
        return self._show(conv, client, state, prefix)

    def _repeat(self, conv: Conversation, client: Client) -> Reply:
        prompt = conv.data.get("prompt")
        if not prompt:
            return self._menu(conv, client, greet=True)
        options = [Option(*o) for o in prompt["opts"]]
        text = "No te entendí 🤔 Por favor elige una de las opciones.\n\n" + prompt["text"]
        return Reply(text=text, options=options, button=prompt["button"], footer=FOOTER if options else None)

    def _choose(self, conv: Conversation, inc: Incoming) -> str | None:
        opts = (conv.data.get("prompt") or {}).get("opts", [])
        ids = [o[0] for o in opts]
        if inc.option_id:
            return inc.option_id if inc.option_id in ids or inc.option_id in GLOBAL_ACTIONS else None

        t = normalize(inc.text)
        if not t:
            return None
        if "si" in ids and t in YES_WORDS:
            return "si"
        if "no" in ids and t in NO_WORDS:
            return "no"
        if conv.state == "elegir_hora" and (by_time := self._match_time(t, ids)):
            return by_time
        exact = [o[0] for o in opts if normalize(o[1]) == t]
        if exact:
            return exact[0]
        if t.isdigit():
            n = int(t)
            return ids[n - 1] if 1 <= n <= len(ids) else None
        if len(t) >= 3:
            partial = [o[0] for o in opts if t in normalize(o[1])]
            if len(partial) == 1:
                return partial[0]
        return None

    @staticmethod
    def _match_time(t: str, ids: list[str]) -> str | None:
        """Acepta '3pm', '3:30', '15:30', '10 am' cuando la clienta escribe la hora."""
        m = re.fullmatch(r"(\d{1,2})(?: ?(\d{2}))? ?(am|pm|a m|p m)?", t)
        if not m or (m.group(2) is None and m.group(3) is None):
            return None  # un número solo se interpreta como posición en la lista
        h, minute = int(m.group(1)), int(m.group(2) or 0)
        suffix = (m.group(3) or "").replace(" ", "")
        if suffix == "pm" and h < 12:
            candidates = [h + 12]
        elif suffix == "am":
            candidates = [0 if h == 12 else h]
        else:
            candidates = [h, h + 12] if h < 12 else [h]
        for hh in candidates:
            option_id = f"hora_{hh:02d}{minute:02d}"
            if option_id in ids:
                return option_id
        return None

    # ---------- nombre de clientas nuevas

    def _ask_name(self, conv: Conversation, inc: Incoming) -> Reply:
        profile = clean_name(inc.name)
        conv.data = {"profile": profile}
        options = [Option("nombre_perfil", f"Soy {profile}"[:20])] if profile else []
        text = (
            f"¡Hola! 👋 Te damos la bienvenida a *{settings.business_name}* 💅\n"
            "Soy la asistente virtual. Para atenderte mejor, ¿cómo te llamas?"
        )
        return self._prompt(conv, "pedir_nombre", text, options)

    def _receive_name(self, conv: Conversation, client: Client, inc: Incoming) -> list[Reply]:
        profile = conv.data.get("profile")
        t = normalize(inc.text)
        if profile and (inc.option_id == "nombre_perfil" or t in {"1", "si", normalize(f"soy {profile}")}):
            name = profile
        else:
            name = clean_name(inc.text)
        if not name:
            return [Reply("¿Me regalas tu nombre, por favor? 😊")]
        client.name = name
        intro = f"¡Mucho gusto, {first_name(name)}! 😊\n¿En qué te puedo ayudar hoy?"
        return [self._menu(conv, client, intro=intro)]

    # ---------- menú principal

    def _menu(self, conv: Conversation, client: Client, greet: bool = False, intro: str | None = None) -> Reply:
        if intro:
            text = intro
        elif greet:
            text = (
                f"¡Hola, {first_name(client.name)}! 💅 Soy la asistente virtual de *{settings.business_name}*.\n"
                "¿En qué te puedo ayudar?"
            )
        else:
            text = "¿En qué más te puedo ayudar?"
        conv.data = {}
        return self._prompt(conv, "menu", text, MAIN_MENU)

    def _action(self, conv: Conversation, client: Client, action: str) -> list[Reply]:
        conv.data = {}
        if action == "menu":
            return [self._menu(conv, client)]
        if action == "agendar":
            return [self._go(conv, client, "elegir_servicio")]
        if action == "cancelar":
            return [self._go(conv, client, "cancelar_elegir")]
        if action == "mis_citas":
            return [self._my_appointments(conv, client)]
        if action == "servicios":
            return [self._prompt(conv, "menu", self._services_text(), [OPT_AGENDAR, OPT_MENU])]
        if action == "info":
            text = f"*{settings.business_name}*\n\n{settings.info_text}"
            return [self._prompt(conv, "menu", text, [OPT_AGENDAR, OPT_MENU])]
        if action == "humano":
            conv.state = "humano"
            conv.human_until = self.now + timedelta(hours=settings.human_handoff_hours)
            notice = (
                f"🙋 *{client.name or client.phone}* ({client.phone}) quiere hablar con alguien.\n"
                "Escribe *menu* → Clientas esperando para responderle."
            )
            return [
                Reply(
                    "Listo 🙋‍♀️ Le avisé al equipo; en breve alguien te responde por aquí.\n"
                    "Si quieres volver a la asistente virtual, escribe *menu*."
                )
            ] + [Reply(notice, to=phone) for phone in owner_phones(self.db)]
        return [self._menu(conv, client)]

    def _services_text(self) -> str:
        lines = [
            f"• *{s.name}* — {precio(s.price)} ({s.duration_min} min)"
            + (f"\n   _{s.description}_" if s.description else "")
            for s in self._bookable_services()
        ]
        if not lines:
            return "Pronto publicaremos nuestros servicios 💅"
        return "*Nuestros servicios* 💅\n\n" + "\n".join(lines)

    def _my_appointments(self, conv: Conversation, client: Client) -> Reply:
        appts = upcoming_for_client(self.db, client.id, self.now)
        if not appts:
            return self._prompt(conv, "menu", "No tienes citas próximas 🗓️ ¿Quieres agendar una?", [OPT_AGENDAR, OPT_MENU])
        lines = [
            f"• *{dia_corto(a.start)}, {hora(a.start)}* — {a.service.name} con {a.staff.name}" for a in appts
        ]
        text = "Tus próximas citas 🗓️\n\n" + "\n".join(lines)
        return self._prompt(conv, "menu", text, [Option("cancelar", "❌ Cancelar una"), OPT_MENU])

    def _bookable_services(self) -> list[Service]:
        services = self.db.scalars(select(Service).where(Service.active).order_by(Service.name))
        return [s for s in services if any(st.active for st in s.staff)]

    # ---------- agendar: pantallas

    def _screen_elegir_servicio(self, conv: Conversation, client: Client) -> Screen:
        services = self._bookable_services()
        if not services:
            return Screen("Por ahora no tenemos servicios disponibles para agendar 😕", [OPT_HUMANO, OPT_MENU])
        options = [
            Option(f"srv_{s.id}", s.name, f"{precio(s.price)} · {s.duration_min} min") for s in services
        ]
        return Screen("¿Qué servicio quieres agendar? 💅", options, "Ver servicios")

    def _screen_elegir_trabajadora(self, conv: Conversation, client: Client) -> Screen:
        service = self.db.get(Service, conv.data["service_id"])
        staff = availability.staff_for_service(self.db, service.id)
        options = [Option("stf_0", "✨ Sin preferencia", "La primera disponible")]
        options += [Option(f"stf_{s.id}", s.name) for s in staff]
        return Screen(f"¿Con quién quieres tu *{service.name}*?", options, "Ver profesionales")

    def _screen_elegir_dia(self, conv: Conversation, client: Client) -> Screen:
        staff_id = conv.data.get("staff_id") or None
        days = availability.available_days(self.db, conv.data["service_id"], staff_id, self.now, self.lead_minutes)
        if not days:
            who = f"con {self.db.get(Staff, staff_id).name} " if staff_id else ""
            options = [OPT_HUMANO, OPT_MENU]
            if staff_id and len(availability.staff_for_service(self.db, conv.data["service_id"])) > 1:
                options.insert(0, Option("cambiar_trabajadora", "👥 Otra profesional"))
            return Screen(
                f"No encontré horarios libres {who}en los próximos {settings.booking_days_ahead} días 😕",
                options,
            )
        options = [
            Option(f"dia_{d.isoformat()}", dia_relativo(d, self.now.date()), f"{n} horario{'s' if n > 1 else ''} libre{'s' if n > 1 else ''}")
            for d, n in days
        ]
        return Screen("¿Qué día te queda mejor? 📅", options, "Ver días")

    def _screen_elegir_hora(self, conv: Conversation, client: Client) -> Screen:
        day = date.fromisoformat(conv.data["day"])
        slots = availability.available_slots(
            self.db, conv.data["service_id"], day, conv.data.get("staff_id") or None, self.now, self.lead_minutes
        )
        options = [Option(f"hora_{s.start:%H%M}", hora(s.start)) for s in slots]
        return Screen(
            f"Horarios disponibles el *{dia_largo(day)}* 🕒\n¿Cuál prefieres?",
            options,
            "Ver horarios",
            extra=[Option("otro_dia", "📅 Otro día")],
        )

    def _screen_confirmar(self, conv: Conversation, client: Client) -> Screen:
        service = self.db.get(Service, conv.data["service_id"])
        staff_id = conv.data.get("staff_id")
        start = datetime.fromisoformat(conv.data["start"])
        who = self.db.get(Staff, staff_id).name if staff_id else "La primera profesional disponible"
        text = (
            "Revisa tu cita 👇\n\n"
            f"💅 *{service.name}*\n"
            f"👩 {who}\n"
            f"📅 {dia_largo(start).capitalize()}\n"
            f"🕒 {hora(start)}\n"
            f"💰 {precio(service.price)} · {service.duration_min} min\n\n"
            "¿La confirmo?"
        )
        options = [Option("si", "✅ Confirmar"), Option("otra_hora", "🕒 Cambiar hora"), Option("no", "❌ No, gracias")]
        return Screen(text, options)

    # ---------- agendar: respuestas

    def _on_elegir_servicio(self, conv: Conversation, client: Client, choice: str) -> list[Reply]:
        if not choice.startswith("srv_"):
            return [self._repeat(conv, client)]
        service_id = int(choice[4:])
        staff = availability.staff_for_service(self.db, service_id)
        if not staff:
            return [self._go(conv, client, "elegir_servicio", prefix="Ese servicio no está disponible ahora 😕")]
        conv.data["service_id"] = service_id
        if len(staff) == 1:
            conv.data["staff_id"] = staff[0].id
            return [self._to_days(conv, client)]
        return [self._go(conv, client, "elegir_trabajadora")]

    def _on_elegir_trabajadora(self, conv: Conversation, client: Client, choice: str) -> list[Reply]:
        if not choice.startswith("stf_"):
            return [self._repeat(conv, client)]
        conv.data["staff_id"] = int(choice[4:])  # 0 = sin preferencia
        return [self._to_days(conv, client)]

    def _to_days(self, conv: Conversation, client: Client) -> Reply:
        """Calendario nativo de WhatsApp si está configurado; si no, la lista de días."""
        if not (self.use_flows and settings.whatsapp_flow_id and self.channel == "whatsapp"):
            return self._go(conv, client, "elegir_dia")
        data = flows.calendar_data(self.db, conv, self.now)
        if not data.pop("has_free_days"):
            return self._go(conv, client, "elegir_dia")  # muestra el mensaje de "sin cupo"
        service = self.db.get(Service, conv.data["service_id"])
        token = flows.new_flow_token(conv.phone)
        conv.data.pop("prompt", None)
        conv.data["flow_token"] = token
        conv.state = flows.CALENDAR_STATE
        return Reply(
            text=(
                f"📅 Toca *Abrir calendario* para elegir el día y la hora de tu *{service.name}*.\n\n"
                "Si no te abre, escribe *lista*."
            ),
            footer=FOOTER,
            flow={"token": token, "cta": "Abrir calendario", "screen": flows.FIRST_SCREEN, "data": data},
        )

    def _flow_done(self, conv: Conversation, client: Client, data: dict) -> list[Reply]:
        cita = str(data.get("cita", ""))
        appt = self.db.get(Appointment, int(cita)) if cita.isdigit() else None
        if appt is None or appt.client_id != client.id:
            return [self._menu(conv, client, intro="No pude confirmar la cita del calendario 😕 ¿Lo intentamos de nuevo?")]
        conv.state = "inicio"
        conv.data = {}
        return self._booked(client, appt)

    def _on_elegir_dia(self, conv: Conversation, client: Client, choice: str) -> list[Reply]:
        if choice == "cambiar_trabajadora":
            return [self._go(conv, client, "elegir_trabajadora")]
        if not choice.startswith("dia_"):
            return [self._repeat(conv, client)]
        conv.data["day"] = choice[4:]
        return [self._go_to_hours(conv, client)]

    def _go_to_hours(self, conv: Conversation, client: Client, prefix: str | None = None) -> Reply:
        day = date.fromisoformat(conv.data["day"])
        if availability.available_slots(
            self.db, conv.data["service_id"], day, conv.data.get("staff_id") or None, self.now, self.lead_minutes
        ):
            return self._go(conv, client, "elegir_hora", prefix=prefix)
        return self._go(conv, client, "elegir_dia", prefix="😕 Ese día ya no tiene horarios libres. Elige otro:")

    def _on_elegir_hora(self, conv: Conversation, client: Client, choice: str) -> list[Reply]:
        if choice == "otro_dia":
            return [self._go(conv, client, "elegir_dia")]
        if not choice.startswith("hora_"):
            return [self._repeat(conv, client)]
        hhmm = choice[5:]
        start = datetime.combine(date.fromisoformat(conv.data["day"]), time(int(hhmm[:2]), int(hhmm[2:])))
        conv.data["start"] = start.isoformat()
        return [self._go(conv, client, "confirmar")]

    def _on_confirmar(self, conv: Conversation, client: Client, choice: str) -> list[Reply]:
        if choice == "otra_hora":
            return [self._go_to_hours(conv, client)]
        if choice == "no":
            return [self._menu(conv, client, intro="Listo, no agendé nada 👍\n¿Te ayudo con algo más?")]
        if choice != "si":
            return [self._repeat(conv, client)]

        start = datetime.fromisoformat(conv.data["start"])
        try:
            appt = book_slot(
                self.db, client, conv.data["service_id"], start, conv.data.get("staff_id") or None, now=self.now
            )
        except BookingError:
            return [self._go_to_hours(conv, client, prefix="😕 Ese horario se acaba de ocupar. Elige otro:")]

        conv.state = "inicio"
        conv.data = {}
        return self._booked(client, appt)

    def _booked(self, client: Client, appt: Appointment) -> list[Reply]:
        return staff_notice(
            appt.staff,
            f"🔔 *Nueva cita* por WhatsApp\n{appt_summary(appt)}",
            skip=client.phone,
        ) + [
            Reply(
                f"✅ *¡Listo, {first_name(client.name)}! Tu cita quedó agendada.*\n\n"
                f"💅 {appt.service.name}\n"
                f"👩 Con {appt.staff.name}\n"
                f"📅 {dia_largo(appt.start).capitalize()}\n"
                f"🕒 {hora(appt.start)}\n"
                f"💰 {precio(appt.service.price)}\n\n"
                "Te esperamos 💖\nSi necesitas ver o cancelar tu cita, escribe *menu*."
            )
        ]

    # ---------- cancelar

    def _screen_cancelar_elegir(self, conv: Conversation, client: Client) -> Screen:
        appts = upcoming_for_client(self.db, client.id, self.now)
        if not appts:
            return Screen("No tienes citas próximas para cancelar 🗓️", [OPT_AGENDAR, OPT_MENU])
        options = [
            Option(f"cita_{a.id}", f"{dia_corto(a.start)} {hora(a.start)}", f"{a.service.name} con {a.staff.name}")
            for a in appts
        ]
        return Screen("¿Cuál cita quieres cancelar?", options, "Ver mis citas")

    def _screen_cancelar_confirmar(self, conv: Conversation, client: Client) -> Screen:
        appt = self.db.get(Appointment, conv.data["appt_id"])
        text = (
            f"¿Segura que quieres cancelar tu cita de *{appt.service.name}* "
            f"el {dia_largo(appt.start)} a las {hora(appt.start)}?"
        )
        return Screen(text, [Option("si", "Sí, cancelarla"), Option("no", "No, mantenerla")])

    def _on_cancelar_elegir(self, conv: Conversation, client: Client, choice: str) -> list[Reply]:
        appt = self.db.get(Appointment, int(choice[5:])) if choice.startswith("cita_") else None
        if not appt or appt.client_id != client.id or appt.status != CONFIRMADA or appt.start < self.now:
            return [self._repeat(conv, client)]
        if not can_client_cancel(appt, self.now):
            text = (
                f"Tu cita es en menos de {settings.cancel_min_hours} horas, así que no puedo cancelarla por aquí 🙏\n"
                "¿Quieres que te comunique con alguien del equipo?"
            )
            return [self._prompt(conv, "menu", text, [OPT_HUMANO, OPT_MENU])]
        conv.data["appt_id"] = appt.id
        return [self._go(conv, client, "cancelar_confirmar")]

    def _on_cancelar_confirmar(self, conv: Conversation, client: Client, choice: str) -> list[Reply]:
        if choice == "no":
            conv.state = "inicio"
            conv.data = {}
            return [Reply("¡Perfecto! Tu cita sigue en pie 👍 Te esperamos.")]
        if choice != "si":
            return [self._repeat(conv, client)]
        appt = self.db.get(Appointment, conv.data["appt_id"])
        try:
            cancel_appointment(self.db, appt, by_client=True, now=self.now)
        except BookingError as exc:
            return [self._menu(conv, client, intro=f"{exc}\n¿Te ayudo con algo más?")]
        conv.data = {}
        text = f"Tu cita del {dia_largo(appt.start)} a las {hora(appt.start)} fue cancelada ✅"
        return [self._prompt(conv, "menu", text, [Option("agendar", "📅 Agendar otra"), OPT_MENU])] + staff_notice(
            appt.staff, f"❌ *Cita cancelada* por la clienta\n{appt_summary(appt)}"
        )

    def _forward_to_team(self, client: Client, inc: Incoming) -> list[Reply]:
        """Mientras atiende una persona, lo que escribe la clienta le llega a quien tiene abierto su chat."""
        if not inc.text:
            return []
        return [
            Reply(f"💬 *{client.name or client.phone}:* {inc.text}", to=conv.phone)
            for conv in self.db.scalars(select(Conversation).where(Conversation.state == "eq_chat"))
            if conv.data.get("chat_phone") == client.phone
        ]


# ---------------------------------------------------------------- avisos al equipo


def appt_summary(appt: Appointment) -> str:
    return (
        f"👤 {appt.client.name or 'Sin nombre'} ({appt.client.phone})\n"
        f"💅 {appt.service.name} con {appt.staff.name}\n"
        f"📅 {dia_largo(appt.start).capitalize()}, {hora(appt.start)}"
    )


def staff_notice(staff: Staff | None, text: str, skip: str | None = None) -> list[Reply]:
    """Aviso por WhatsApp a una trabajadora (si tiene celular y no es quien escribió)."""
    if staff is None or not staff.phone or staff.phone == skip:
        return []
    return [Reply(text, to=staff.phone)]


def owner_phones(db: Session) -> list[str]:
    phones = set(settings.admin_phones)
    phones |= {
        s.phone for s in db.scalars(select(Staff).where(Staff.role == DUENA, Staff.active)) if s.phone
    }
    return sorted(phones)


# ---------------------------------------------------------------- servicio usado por los canales


def process_incoming(db: Session, inc: Incoming, now: datetime | None = None) -> list[Reply]:
    """Registra el mensaje, lo pasa por el bot que corresponda (clienta o equipo) y guarda todo.

    Las respuestas con `to` vacío van a quien escribió; las demás son avisos a otros números.
    """
    from app.bot.team import TeamBot, team_member  # import aquí para evitar el ciclo

    now = now or now_local()
    phone = normalize_phone(inc.phone)
    db.add(Message(phone=phone, direction="in", text=inc.text or f"[{inc.kind}]", created_at=now))
    member = team_member(db, phone)
    bot = TeamBot(db, now, member) if member else Bot(db, now)
    replies = bot.handle(inc)
    for reply in replies:
        db.add(Message(phone=reply.to or phone, direction="out", text=reply.as_log(), created_at=now))
    db.commit()
    return replies
