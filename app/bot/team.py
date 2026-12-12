"""Menú del equipo por WhatsApp: todo lo que antes era el panel web.

Quién lo ve:
  * trabajadoras activas cuyo celular está registrado (Staff.phone),
  * la dueña: Staff con rol "duena" o cualquier número de ADMIN_PHONES.

Trabajadora: agenda (hoy, mañana, otro día), agendar a una clienta, bloquear horario,
ver/quitar bloqueos y marcar asistencia. Solo ve lo suyo.
Dueña: lo mismo para todo el equipo, más clientas esperando (chat a través del bot),
servicios y precios, y equipo y horarios.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.availability import work_blocks
from app.booking import BookingError, book_slot, get_or_create_client, parse_co_phone
from app.bot.engine import (
    MENU_WORDS,
    MORE,
    Bot,
    Screen,
    appt_summary,
    clean_name,
    first_name,
    is_greeting,
    normalize,
    staff_notice,
)
from app.bot.messages import Incoming, Option, Reply
from app.config import settings
from app.formatting import DIAS_CORTOS, dia_corto, dia_largo, dia_relativo, hora, precio
from app.models import (
    CANCELADA,
    COMPLETADA,
    CONFIRMADA,
    DUENA,
    NO_ASISTIO,
    TRABAJADORA,
    Appointment,
    Client,
    Conversation,
    Message,
    Service,
    Staff,
    TimeOff,
    WorkingHours,
)

OPT_TEAM_MENU = Option("menu", "🏠 Menú")
WORKER_MENU = [
    Option("eq_hoy", "📋 Agenda de hoy"),
    Option("eq_manana", "📅 Agenda de mañana"),
    Option("eq_otro_dia", "🗓️ Agenda otro día"),
    Option("eq_agendar", "➕ Agendar a una clienta"),
    Option("eq_bloquear", "⛔ Bloquear horario"),
    Option("eq_bloqueos", "🔓 Ver/quitar bloqueos"),
    Option("eq_asistencia", "✅ Marcar asistencia"),
]
OWNER_EXTRA = ["eq_espera", "eq_servicios", "eq_equipo"]
TEAM_ACTIONS = {o.id for o in WORKER_MENU} | set(OWNER_EXTRA) | {"menu"}

# Estados donde se espera texto libre (no una opción de lista)
TEXT_STATES = {
    "eq_cliente_tel", "eq_cliente_nombre",
    "eq_serv_precio", "eq_serv_dur", "eq_serv_nuevo_nombre", "eq_serv_nuevo_dur", "eq_serv_nuevo_precio",
    "eq_trab_horario", "eq_trab_tel", "eq_nueva_nombre", "eq_nueva_tel", "eq_nueva_horario",
}
STATUS_ICON = {CONFIRMADA: "🕒", COMPLETADA: "✅", NO_ASISTIO: "🚫"}
STATUS_LABEL = {COMPLETADA: "atendida", NO_ASISTIO: "no vino", CANCELADA: "cancelada", CONFIRMADA: "confirmada"}
SCHEDULE_HELP = (
    "Escribe el horario así:\n*lun-vie 9-13 y 14-19, sab 9-15*\n\n"
    "Los días que no escribas quedan libres."
)


# ---------------------------------------------------------------- quién es del equipo


def team_member(db: Session, phone: str) -> Staff | None:
    staff = db.scalar(select(Staff).where(Staff.phone == phone, Staff.active))
    if staff:
        return staff
    if phone in settings.admin_phones:
        staff = db.scalar(select(Staff).where(Staff.phone == phone))
        if staff is None:
            staff = Staff(name="Administración", phone=phone, role=DUENA)
            db.add(staff)
        staff.role, staff.active = DUENA, True
        db.flush()
        return staff
    return None


def is_owner(staff: Staff) -> bool:
    return staff.role == DUENA or (staff.phone or "") in settings.admin_phones


def workers(db: Session) -> list[Staff]:
    """Personas activas que atienden (tienen horario)."""
    return [s for s in db.scalars(select(Staff).where(Staff.active).order_by(Staff.name)) if s.hours]


# ---------------------------------------------------------------- horarios escritos a mano

_DAY_KEYS = {"lun": 0, "mar": 1, "mie": 2, "jue": 3, "vie": 4, "sab": 5, "dom": 6}
_DAY = r"(lun|mar|mie|jue|vie|sab|dom)[a-z]*"
_DAY_RE = re.compile(rf"\b{_DAY}(?:\s*(?:-|al|a|hasta)\s*{_DAY})?")
_TIME_RE = re.compile(
    r"(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?\s*(?:-|a|hasta)\s*(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?"
)


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.replace("–", "-").replace("—", "-")
    return re.sub(r"\b([ap])\.?\s?m\b\.?", r"\1m", text)


def _to_time(h: str, m: str | None, suffix: str | None, after: time | None = None) -> time | None:
    hour, minute = int(h), int(m or 0)
    if suffix == "pm" and hour < 12:
        hour += 12
    elif suffix == "am" and hour == 12:
        hour = 0
    elif suffix is None:
        if after is None and 1 <= hour <= 6:  # "2-7" se entiende de la tarde
            hour += 12
        elif after is not None and hour < 12 and (hour, minute) <= (after.hour, after.minute):
            hour += 12  # "9-1" -> hasta la 1 pm
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return time(hour, minute)


def parse_schedule(text: str) -> list[tuple[int, time, time]] | None:
    """'lun-vie 9-13 y 14-19, sab 9-15' -> [(0, 9:00, 13:00), (0, 14:00, 19:00), ..., (5, 9:00, 15:00)]"""
    result: list[tuple[int, time, time]] = []
    pending: list[int] = []
    for segment in re.split(r"[,;\n]+", _plain(text or "")):
        days: list[int] = []
        for m in _DAY_RE.finditer(segment):
            a = _DAY_KEYS[m.group(1)]
            b = _DAY_KEYS[m.group(2)] if m.group(2) else a
            days += list(range(a, b + 1)) if a <= b else list(range(a, 7)) + list(range(0, b + 1))
        ranges = []
        for m in _TIME_RE.finditer(_DAY_RE.sub(" ", segment)):
            start = _to_time(m.group(1), m.group(2), m.group(3))
            end = _to_time(m.group(4), m.group(5), m.group(6), after=start)
            if start is None or end is None or end <= start:
                return None
            ranges.append((start, end))
        if days and not ranges:
            pending += days  # "lun, mie 9-13": los días esperan sus horas
            continue
        if ranges:
            target = pending + days
            if not target:
                return None
            pending = []
            result += [(d, s, e) for d in sorted(set(target)) for s, e in ranges]
    return result or None


def schedule_text(staff: Staff) -> str:
    if not staff.hours:
        return "Sin horario"
    lines = []
    for d in range(7):
        blocks = [f"{hora(h.start)}–{hora(h.end)}" for h in staff.hours if h.weekday == d]
        if blocks:
            lines.append(f"{DIAS_CORTOS[d]}: {', '.join(blocks)}")
    return "\n".join(lines)


def _parse_int(text: str) -> int | None:
    digits = re.sub(r"[^\d]", "", text or "")
    return int(digits) if digits else None


# ---------------------------------------------------------------- bot del equipo


class TeamBot(Bot):
    lead_minutes = 0  # el equipo puede agendar a quien llega en el momento
    use_flows = False  # el equipo agenda con listas (más rápido para ellas)

    def __init__(self, db: Session, now: datetime | None, member: Staff):
        super().__init__(db, now)
        self.me = member

    @property
    def owner(self) -> bool:
        return is_owner(self.me)

    def handle(self, inc: Incoming) -> list[Reply]:
        conv = self._conversation(self.me.phone)
        replies = self._route_team(conv, inc)
        conv.updated_at = self.now
        return replies

    def _route_team(self, conv: Conversation, inc: Incoming) -> list[Reply]:
        t = normalize(inc.text)
        if not inc.text and not inc.option_id:
            return [Reply("Por ahora solo puedo leer mensajes de texto 🙈 Escribe *menu*.")]

        if conv.state == "eq_chat" and not inc.option_id:
            if t == "terminar":
                return self._end_chat(conv)
            if t not in MENU_WORDS:
                return self._relay(conv, inc)

        if inc.option_id in TEAM_ACTIONS:
            return self._team_action(conv, inc.option_id)

        expired = self.now - conv.updated_at > timedelta(minutes=settings.session_timeout_minutes)
        in_flow = conv.state.startswith("eq_") or conv.state.startswith("elegir_") or conv.state == "confirmar"
        if not in_flow or expired or t in MENU_WORDS or is_greeting(t):
            return [self._team_menu(conv, greet=True)]

        if conv.state in TEXT_STATES and not inc.option_id:
            return getattr(self, f"_text_{conv.state}")(conv, (inc.text or "").strip())

        choice = self._choose(conv, inc)
        if choice in TEAM_ACTIONS:
            return self._team_action(conv, choice)
        if choice == MORE:
            conv.data["page"] = conv.data.get("page", 0) + 1
            return [self._show(conv, self.me, conv.state)]
        handler = getattr(self, f"_on_{conv.state}", None)
        if choice is None or handler is None:
            return [self._repeat(conv, self.me)]
        return handler(conv, self.me, choice)

    # ---------- menú

    def _team_menu(self, conv: Conversation, greet: bool = False, intro: str | None = None) -> Reply:
        if intro:
            text = intro
        elif greet:
            role = "administración" if self.owner else "equipo"
            text = f"¡Hola, {first_name(self.me.name)}! 👋 Este es el menú de {role} de *{settings.business_name}*."
        else:
            text = "¿Qué más hacemos?"
        options = list(WORKER_MENU)
        if self.owner:
            waiting = len(self._waiting_clients())
            options += [
                Option("eq_espera", f"🙋 Clientas esperando ({waiting})" if waiting else "🙋 Clientas esperando"),
                Option("eq_servicios", "💅 Servicios y precios"),
                Option("eq_equipo", "👥 Equipo y horarios"),
            ]
        conv.data = {}
        return self._prompt(conv, "eq_menu", text, options, "Ver menú")

    def _menu(self, conv, client, greet: bool = False, intro: str | None = None) -> Reply:
        """Los flujos heredados del bot de clientas vuelven al menú del equipo."""
        return self._team_menu(conv, greet=greet, intro=intro)

    def _done(self, conv: Conversation, text: str) -> list[Reply]:
        return [self._team_menu(conv, intro=f"{text}\n\n¿Qué más hacemos?")]

    def _ask(self, conv: Conversation, state: str, text: str) -> list[Reply]:
        return [self._prompt(conv, state, text, [OPT_TEAM_MENU])]

    def _team_action(self, conv: Conversation, action: str) -> list[Reply]:
        conv.data = {}
        today = self.now.date()
        if action == "eq_hoy":
            return self._agenda(conv, today)
        if action == "eq_manana":
            return self._agenda(conv, today + timedelta(days=1))
        if action == "eq_otro_dia":
            return [self._go(conv, self.me, "eq_dia_agenda")]
        if action == "eq_agendar":
            return self._ask(conv, "eq_cliente_tel", "📱 Escribe el celular de la clienta (ej. 300 123 4567)")
        if action == "eq_bloquear":
            if self.owner:
                return [self._go(conv, self.me, "eq_bloq_quien")]
            conv.data["staff_id"] = self.me.id
            return [self._go(conv, self.me, "eq_bloq_dia")]
        if action == "eq_bloqueos":
            return [self._go(conv, self.me, "eq_bloqueos")]
        if action == "eq_asistencia":
            return [self._go(conv, self.me, "eq_asist")]
        if self.owner and action == "eq_espera":
            return [self._go(conv, self.me, "eq_espera")]
        if self.owner and action == "eq_servicios":
            return [self._go(conv, self.me, "eq_serv")]
        if self.owner and action == "eq_equipo":
            return [self._go(conv, self.me, "eq_equipo")]
        return [self._team_menu(conv)]

    def _visible_staff(self) -> list[Staff]:
        return workers(self.db) if self.owner else [self.me]

    def _can_touch(self, staff_id: int) -> bool:
        return self.owner or staff_id == self.me.id

    # ---------- agenda

    def _agenda(self, conv: Conversation, day: date) -> list[Reply]:
        start = datetime.combine(day, time.min)
        end = start + timedelta(days=1)
        staff = self._visible_staff()
        ids = [s.id for s in staff]
        appts = list(
            self.db.scalars(
                select(Appointment)
                .where(Appointment.staff_id.in_(ids), Appointment.status != CANCELADA,
                       Appointment.start >= start, Appointment.start < end)
                .order_by(Appointment.start)
            )
        )
        offs = list(
            self.db.scalars(
                select(TimeOff)
                .where(TimeOff.staff_id.in_(ids), TimeOff.start < end, TimeOff.end > start)
                .order_by(TimeOff.start)
            )
        )
        lines = [f"📋 *Agenda — {dia_largo(day)}*"]
        if not staff:
            lines.append("\nAún no hay trabajadoras con horario. Agrégalas en 👥 Equipo y horarios.")
        for s in staff:
            blocks = work_blocks(s, day)
            mine = [a for a in appts if a.staff_id == s.id]
            my_offs = [o for o in offs if o.staff_id == s.id]
            if self.owner:
                lines.append(f"\n👩 *{s.name}*" + ("" if blocks else " — no trabaja"))
            elif not blocks:
                lines.append("\nNo trabajas este día.")
            for a in mine:
                lines.append(
                    f"{STATUS_ICON.get(a.status, '🕒')} {hora(a.start)}–{hora(a.end)} · {a.service.name}"
                    f" · {a.client.name or a.client.phone}"
                )
            for o in my_offs:
                a, b = max(o.start, start), min(o.end, end)
                when = "todo el día" if (a, b) == (start, end) else f"{hora(a)}–{hora(b)}"
                lines.append(f"⛔ {when} · {o.reason or 'Bloqueo'}")
            if blocks and not mine and not my_offs:
                lines.append("   Sin citas")
        if self.owner and appts:
            lines.append(f"\n*Total:* {len(appts)} cita(s) · {precio(sum(a.service.price for a in appts))}")
        follow = self._prompt(
            conv, "eq_menu", "¿Algo más?", [Option("eq_asistencia", "✅ Marcar asistencia"), OPT_TEAM_MENU]
        )
        return [Reply("\n".join(lines)), follow]

    def _screen_eq_dia_agenda(self, conv, me) -> Screen:
        today = self.now.date()
        options = [
            Option(f"d_{(today + timedelta(days=i)).isoformat()}", dia_relativo(today + timedelta(days=i), today))
            for i in range(settings.booking_days_ahead + 1)
        ]
        return Screen("¿Qué día quieres ver? 🗓️", options, "Ver días")

    def _on_eq_dia_agenda(self, conv, me, choice: str) -> list[Reply]:
        if not choice.startswith("d_"):
            return [self._repeat(conv, me)]
        return self._agenda(conv, date.fromisoformat(choice[2:]))

    # ---------- agendar a una clienta (reutiliza las pantallas del bot de clientas)

    def _text_eq_cliente_tel(self, conv, text: str) -> list[Reply]:
        phone = parse_co_phone(text)
        if not phone:
            return [Reply("Ese número no parece válido 🤔 Escríbelo así: 300 123 4567")]
        conv.data["for_phone"] = phone
        client = self.db.scalar(select(Client).where(Client.phone == phone))
        if client and client.name:
            conv.data["for_name"] = client.name
            return [self._go(conv, self.me, "elegir_servicio")]
        return self._ask(conv, "eq_cliente_nombre", "Es una clienta nueva ✨ ¿Cómo se llama?")

    def _text_eq_cliente_nombre(self, conv, text: str) -> list[Reply]:
        name = clean_name(text) or (text.strip().title() if 2 <= len(text.strip()) <= 60 else None)
        if not name:
            return [Reply("Escribe el nombre de la clienta, por favor.")]
        client = get_or_create_client(self.db, conv.data["for_phone"])
        client.name = name
        conv.data["for_name"] = name
        return [self._go(conv, self.me, "elegir_servicio")]

    def _screen_elegir_servicio(self, conv, me) -> Screen:
        screen = super()._screen_elegir_servicio(conv, me)
        screen.text = screen.text.replace("¿Qué servicio quieres agendar?", f"¿Qué servicio para *{conv.data.get('for_name')}*?")
        return screen

    def _on_elegir_servicio(self, conv, me, choice: str) -> list[Reply]:
        if not self.owner and choice.startswith("srv_"):
            service = self.db.get(Service, int(choice[4:]))
            if service and self.me in service.staff:
                conv.data.update(service_id=service.id, staff_id=self.me.id)
                return [self._go(conv, me, "elegir_dia")]
        return super()._on_elegir_servicio(conv, me, choice)

    def _screen_confirmar(self, conv, me) -> Screen:
        screen = super()._screen_confirmar(conv, me)
        screen.text = screen.text.replace("Revisa tu cita 👇", f"Cita para *{conv.data.get('for_name')}* 👇")
        return screen

    def _on_confirmar(self, conv, me, choice: str) -> list[Reply]:
        if choice != "si":
            return super()._on_confirmar(conv, me, choice)
        client = get_or_create_client(self.db, conv.data["for_phone"])
        start = datetime.fromisoformat(conv.data["start"])
        try:
            appt = book_slot(
                self.db, client, conv.data["service_id"], start, conv.data.get("staff_id") or None,
                now=self.now, source="equipo", lead_minutes=0,
            )
        except BookingError:
            return [self._go_to_hours(conv, me, prefix="😕 Ese horario se acaba de ocupar. Elige otro:")]
        notice = staff_notice(appt.staff, f"🔔 *Nueva cita* (agendada por {self.me.name})\n{appt_summary(appt)}",
                              skip=self.me.phone)
        return self._done(conv, f"✅ *Cita agendada*\n{appt_summary(appt)}\n\nRecuerda avisarle a la clienta 😉") + notice

    # ---------- bloquear horario

    def _screen_eq_bloq_quien(self, conv, me) -> Screen:
        options = [Option(f"st_{s.id}", s.name) for s in workers(self.db)]
        if not options:
            return Screen("Aún no hay trabajadoras con horario.", [OPT_TEAM_MENU])
        return Screen("¿A quién le bloqueamos horario?", options, "Ver equipo")

    def _on_eq_bloq_quien(self, conv, me, choice: str) -> list[Reply]:
        if not choice.startswith("st_"):
            return [self._repeat(conv, me)]
        conv.data["staff_id"] = int(choice[3:])
        return [self._go(conv, me, "eq_bloq_dia")]

    def _screen_eq_bloq_dia(self, conv, me) -> Screen:
        staff = self.db.get(Staff, conv.data["staff_id"])
        today = self.now.date()
        days = [today + timedelta(days=i) for i in range(settings.booking_days_ahead + 1)]
        options = [Option(f"d_{d.isoformat()}", dia_relativo(d, today)) for d in days if work_blocks(staff, d)]
        if not options:
            return Screen(f"{staff.name} no tiene horario configurado.", [OPT_TEAM_MENU])
        who = "" if staff.id == self.me.id else f" a *{staff.name}*"
        return Screen(f"¿Qué día bloqueamos{who}? ⛔", options, "Ver días")

    def _on_eq_bloq_dia(self, conv, me, choice: str) -> list[Reply]:
        if not choice.startswith("d_"):
            return [self._repeat(conv, me)]
        conv.data["day"] = choice[2:]
        return [self._go(conv, me, "eq_bloq_inicio")]

    def _block_times(self, conv) -> list[datetime]:
        staff = self.db.get(Staff, conv.data["staff_id"])
        times = []
        for a, b in work_blocks(staff, date.fromisoformat(conv.data["day"])):
            t = a
            while t < b:
                if t >= self.now.replace(second=0) - timedelta(minutes=29):
                    times.append(t)
                t += timedelta(minutes=30)
        return times

    def _screen_eq_bloq_inicio(self, conv, me) -> Screen:
        day = date.fromisoformat(conv.data["day"])
        options = [Option(f"ini_{t:%H%M}", hora(t)) for t in self._block_times(conv)]
        return Screen(
            f"¿Desde qué hora el *{dia_largo(day)}*?", options, "Ver horas",
            extra=[Option("ini_todo", "🌙 Todo el día")],
        )

    def _on_eq_bloq_inicio(self, conv, me, choice: str) -> list[Reply]:
        day = date.fromisoformat(conv.data["day"])
        if choice == "ini_todo":
            start = datetime.combine(day, time.min)
            conv.data.update(start=start.isoformat(), end=(start + timedelta(days=1)).isoformat())
            return [self._go(conv, me, "eq_bloq_conf")]
        if not choice.startswith("ini_"):
            return [self._repeat(conv, me)]
        conv.data["start"] = datetime.combine(day, time(int(choice[4:6]), int(choice[6:8]))).isoformat()
        return [self._go(conv, me, "eq_bloq_fin")]

    def _screen_eq_bloq_fin(self, conv, me) -> Screen:
        start = datetime.fromisoformat(conv.data["start"])
        staff = self.db.get(Staff, conv.data["staff_id"])
        close = max(b for _, b in work_blocks(staff, start.date()))
        options = []
        for minutes, label in [(30, "30 min"), (60, "1 h"), (90, "1 h 30"), (120, "2 h"), (180, "3 h"), (240, "4 h")]:
            end = start + timedelta(minutes=minutes)
            if end <= close:
                options.append(Option(f"fin_{minutes}", f"{label} · hasta {hora(end)}"))
        options.append(Option("fin_cierre", f"Hasta el cierre ({hora(close)})"))
        return Screen(f"Bloqueo desde las *{hora(start)}*. ¿Hasta qué hora?", options, "Ver opciones")

    def _on_eq_bloq_fin(self, conv, me, choice: str) -> list[Reply]:
        start = datetime.fromisoformat(conv.data["start"])
        if choice == "fin_cierre":
            staff = self.db.get(Staff, conv.data["staff_id"])
            end = max(b for _, b in work_blocks(staff, start.date()))
        elif choice.startswith("fin_"):
            end = start + timedelta(minutes=int(choice[4:]))
        else:
            return [self._repeat(conv, me)]
        conv.data["end"] = end.isoformat()
        return [self._go(conv, me, "eq_bloq_conf")]

    def _screen_eq_bloq_conf(self, conv, me) -> Screen:
        staff = self.db.get(Staff, conv.data["staff_id"])
        start, end = datetime.fromisoformat(conv.data["start"]), datetime.fromisoformat(conv.data["end"])
        when = "todo el día" if end - start == timedelta(days=1) else f"{hora(start)} – {hora(end)}"
        overlapping = self.db.scalars(
            select(Appointment).where(
                Appointment.staff_id == staff.id, Appointment.status == CONFIRMADA,
                Appointment.start < end, Appointment.end > start,
            )
        ).all()
        text = f"⛔ Bloquear a *{staff.name}*\n📅 {dia_largo(start).capitalize()}\n🕒 {when}"
        if overlapping:
            text += f"\n\n⚠️ Ojo: hay {len(overlapping)} cita(s) en ese rango. No se cancelan solas."
        return Screen(text, [Option("si", "✅ Bloquear"), Option("no", "❌ No bloquear")])

    def _on_eq_bloq_conf(self, conv, me, choice: str) -> list[Reply]:
        if choice == "no":
            return self._done(conv, "Listo, no bloqueé nada 👍")
        if choice != "si":
            return [self._repeat(conv, me)]
        staff = self.db.get(Staff, conv.data["staff_id"])
        start, end = datetime.fromisoformat(conv.data["start"]), datetime.fromisoformat(conv.data["end"])
        if not self._can_touch(staff.id):
            return self._done(conv, "No tienes permiso para bloquear a otra persona.")
        self.db.add(TimeOff(staff_id=staff.id, start=start, end=end, reason=f"Bloqueado por {self.me.name}"))
        when = "todo el día" if end - start == timedelta(days=1) else f"de {hora(start)} a {hora(end)}"
        notice = staff_notice(staff, f"⛔ {self.me.name} bloqueó tu agenda el {dia_largo(start)} {when}.",
                              skip=self.me.phone)
        return self._done(conv, f"✅ Listo: {staff.name} queda bloqueada el {dia_largo(start)} {when}.") + notice

    # ---------- ver / quitar bloqueos

    def _screen_eq_bloqueos(self, conv, me) -> Screen:
        ids = [s.id for s in self._visible_staff()]
        offs = self.db.scalars(
            select(TimeOff).where(TimeOff.staff_id.in_(ids), TimeOff.end >= self.now).order_by(TimeOff.start).limit(40)
        ).all()
        if not offs:
            return Screen("No hay bloqueos próximos 👍", [OPT_TEAM_MENU])
        options = []
        for o in offs:
            title = f"{dia_corto(o.start)} (todo el día)" if o.end - o.start >= timedelta(days=1) else \
                f"{dia_corto(o.start)} {hora(o.start)}"
            options.append(Option(f"off_{o.id}", title, f"{o.staff.name} · hasta {dia_corto(o.end)} {hora(o.end)}"))
        return Screen("Bloqueos próximos. Toca uno para quitarlo:", options, "Ver bloqueos")

    def _on_eq_bloqueos(self, conv, me, choice: str) -> list[Reply]:
        off = self.db.get(TimeOff, int(choice[4:])) if choice.startswith("off_") else None
        if off is None or not self._can_touch(off.staff_id):
            return [self._repeat(conv, me)]
        conv.data["off_id"] = off.id
        return [self._go(conv, me, "eq_bloqueo_quitar")]

    def _screen_eq_bloqueo_quitar(self, conv, me) -> Screen:
        off = self.db.get(TimeOff, conv.data["off_id"])
        text = (
            f"⛔ *{off.staff.name}*\nDesde: {dia_corto(off.start)} {hora(off.start)}\n"
            f"Hasta: {dia_corto(off.end)} {hora(off.end)}\nMotivo: {off.reason or '—'}\n\n¿Lo quito?"
        )
        return Screen(text, [Option("si", "🔓 Quitar bloqueo"), Option("no", "↩️ Dejarlo")])

    def _on_eq_bloqueo_quitar(self, conv, me, choice: str) -> list[Reply]:
        if choice == "no":
            return self._done(conv, "Listo, el bloqueo sigue 👍")
        off = self.db.get(TimeOff, conv.data.get("off_id"))
        if choice != "si" or off is None:
            return [self._repeat(conv, me)]
        self.db.delete(off)
        return self._done(conv, "🔓 Bloqueo quitado; esas horas vuelven a estar disponibles.")

    # ---------- asistencia

    def _screen_eq_asist(self, conv, me) -> Screen:
        start = datetime.combine(self.now.date(), time.min)
        ids = [s.id for s in self._visible_staff()]
        appts = self.db.scalars(
            select(Appointment)
            .where(Appointment.staff_id.in_(ids), Appointment.status != CANCELADA,
                   Appointment.start >= start, Appointment.start < start + timedelta(days=1))
            .order_by(Appointment.start)
        ).all()
        if not appts:
            return Screen("Hoy no hay citas 🙂", [OPT_TEAM_MENU])
        options = [
            Option(
                f"cita_{a.id}",
                f"{hora(a.start)} {a.client.name or a.client.phone}",
                f"{a.service.name} · {a.staff.name} · {STATUS_LABEL[a.status]}",
            )
            for a in appts
        ]
        return Screen("Citas de hoy. ¿Cuál marcamos?", options, "Ver citas")

    def _on_eq_asist(self, conv, me, choice: str) -> list[Reply]:
        appt = self.db.get(Appointment, int(choice[5:])) if choice.startswith("cita_") else None
        if appt is None or not self._can_touch(appt.staff_id):
            return [self._repeat(conv, me)]
        conv.data["appt_id"] = appt.id
        return [self._go(conv, me, "eq_asist_estado")]

    def _screen_eq_asist_estado(self, conv, me) -> Screen:
        appt = self.db.get(Appointment, conv.data["appt_id"])
        options = [
            Option("st_completada", "✅ Atendida"),
            Option("st_no_asistio", "🚫 No vino"),
            Option("st_cancelada", "❌ Cancelada"),
        ]
        return Screen(f"{appt_summary(appt)}\nEstado: *{STATUS_LABEL[appt.status]}*\n\n¿Cómo la marco?", options)

    def _on_eq_asist_estado(self, conv, me, choice: str) -> list[Reply]:
        status = choice[3:] if choice.startswith("st_") else None
        appt = self.db.get(Appointment, conv.data["appt_id"])
        if status not in (COMPLETADA, NO_ASISTIO, CANCELADA) or not self._can_touch(appt.staff_id):
            return [self._repeat(conv, me)]
        appt.status = status
        appt.cancelled_at = self.now if status == CANCELADA else None
        return self._done(conv, f"Listo ✅ La cita de {appt.client.name or appt.client.phone} quedó como "
                                f"*{STATUS_LABEL[status]}*.")

    # ---------- clientas esperando (dueña)

    def _waiting_clients(self) -> list[Conversation]:
        return list(
            self.db.scalars(
                select(Conversation)
                .where(Conversation.state == "humano", Conversation.human_until > self.now)
                .order_by(Conversation.updated_at)
            )
        )

    def _client_name(self, phone: str) -> str:
        client = self.db.scalar(select(Client).where(Client.phone == phone))
        return client.name if client and client.name else phone

    def _screen_eq_espera(self, conv, me) -> Screen:
        waiting = self._waiting_clients()
        if not waiting:
            return Screen("Nadie está esperando 🎉", [OPT_TEAM_MENU])
        options = [
            Option(f"ch_{c.phone}", self._client_name(c.phone), f"{c.phone} · último mensaje {hora(c.updated_at)}")
            for c in waiting
        ]
        return Screen("🙋 Clientas que pidieron hablar con alguien:", options, "Ver clientas")

    def _on_eq_espera(self, conv, me, choice: str) -> list[Reply]:
        if not choice.startswith("ch_"):
            return [self._repeat(conv, me)]
        phone = choice[3:]
        client_conv = self.db.get(Conversation, phone)
        if client_conv is None:
            return [self._repeat(conv, me)]
        client_conv.state = "humano"
        client_conv.human_until = self.now + timedelta(hours=settings.human_handoff_hours)
        last = self.db.scalars(
            select(Message).where(Message.phone == phone).order_by(Message.id.desc()).limit(6)
        ).all()[::-1]
        history = "\n".join(
            f"{'👤' if m.direction == 'in' else '🤖'} {m.text.splitlines()[0][:100] if m.text else ''}" for m in last
        )
        text = (
            f"💬 Chat con *{self._client_name(phone)}*\n\n{history}\n\n"
            "Todo lo que escribas ahora le llega a ella.\n"
            "Escribe *terminar* para devolverla a la asistente virtual, o *menu* para salir sin cerrar el chat."
        )
        conv.data["chat_phone"] = phone
        return [self._prompt(conv, "eq_chat", text, [Option("eq_fin_chat", "✅ Terminar chat"), OPT_TEAM_MENU])]

    def _on_eq_chat(self, conv, me, choice: str) -> list[Reply]:
        if choice == "eq_fin_chat":
            return self._end_chat(conv)
        return [self._repeat(conv, me)]

    def _relay(self, conv: Conversation, inc: Incoming) -> list[Reply]:
        phone = conv.data.get("chat_phone")
        client_conv = self.db.get(Conversation, phone) if phone else None
        if client_conv is None:
            return [self._team_menu(conv)]
        client_conv.state = "humano"
        client_conv.human_until = self.now + timedelta(hours=settings.human_handoff_hours)
        return [Reply(inc.text, to=phone)]

    def _end_chat(self, conv: Conversation) -> list[Reply]:
        phone = conv.data.get("chat_phone")
        client_conv = self.db.get(Conversation, phone) if phone else None
        replies = []
        if client_conv is not None:
            client_conv.state, client_conv.human_until, client_conv.data = "inicio", None, {}
            replies.append(Reply("¡Gracias por escribirnos! 💖 Si necesitas algo más, escribe *menu*.", to=phone))
        return self._done(conv, "✅ Chat cerrado; la clienta vuelve a la asistente virtual.") + replies

    # ---------- servicios (dueña)

    def _screen_eq_serv(self, conv, me) -> Screen:
        services = self.db.scalars(select(Service).order_by(Service.active.desc(), Service.name)).all()
        options = [
            Option(f"sv_{s.id}", s.name, f"{precio(s.price)} · {s.duration_min} min" + ("" if s.active else " · inactivo"))
            for s in services
        ]
        return Screen("💅 Servicios. Toca uno para editarlo:", options, "Ver servicios",
                      extra=[Option("sv_nuevo", "➕ Nuevo servicio")])

    def _on_eq_serv(self, conv, me, choice: str) -> list[Reply]:
        if choice == "sv_nuevo":
            return self._ask(conv, "eq_serv_nuevo_nombre", "¿Cómo se llama el servicio? (máximo 24 letras)")
        if not choice.startswith("sv_"):
            return [self._repeat(conv, me)]
        conv.data["service_id"] = int(choice[3:])
        return [self._go(conv, me, "eq_serv_accion")]

    def _screen_eq_serv_accion(self, conv, me) -> Screen:
        s = self.db.get(Service, conv.data["service_id"])
        who = ", ".join(st.name for st in s.staff if st.active) or "nadie (no se puede agendar)"
        text = (
            f"💅 *{s.name}*\n💰 {precio(s.price)}\n⏱️ {s.duration_min} min\n👩 Lo hace: {who}\n"
            f"Estado: {'activo' if s.active else 'inactivo'}"
        )
        options = [
            Option("a_precio", "💰 Cambiar precio"),
            Option("a_dur", "⏱️ Cambiar duración"),
            Option("a_toggle", "⛔ Desactivar" if s.active else "✅ Activar"),
        ]
        return Screen(text, options)

    def _on_eq_serv_accion(self, conv, me, choice: str) -> list[Reply]:
        s = self.db.get(Service, conv.data["service_id"])
        if choice == "a_precio":
            return self._ask(conv, "eq_serv_precio", f"Precio actual: {precio(s.price)}\nEscribe el nuevo (ej. 45000)")
        if choice == "a_dur":
            return self._ask(conv, "eq_serv_dur", f"Duración actual: {s.duration_min} min\nEscribe la nueva en minutos")
        if choice == "a_toggle":
            s.active = not s.active
            return self._done(conv, f"Listo: *{s.name}* quedó {'activo ✅' if s.active else 'inactivo ⛔'}.")
        return [self._repeat(conv, me)]

    def _text_eq_serv_precio(self, conv, text: str) -> list[Reply]:
        value = _parse_int(text)
        if value is None:
            return [Reply("Escribe solo el número, ej. 45000")]
        s = self.db.get(Service, conv.data["service_id"])
        s.price = value
        return self._done(conv, f"💰 *{s.name}* ahora cuesta {precio(value)}.")

    def _text_eq_serv_dur(self, conv, text: str) -> list[Reply]:
        value = _parse_int(text)
        if not value or not 5 <= value <= 600:
            return [Reply("Escribe los minutos, ej. 60")]
        s = self.db.get(Service, conv.data["service_id"])
        s.duration_min = value
        return self._done(conv, f"⏱️ *{s.name}* ahora dura {value} min.")

    def _text_eq_serv_nuevo_nombre(self, conv, text: str) -> list[Reply]:
        if not 2 <= len(text) <= 24:
            return [Reply("El nombre debe tener entre 2 y 24 letras (así se ve completo en WhatsApp).")]
        conv.data["new_name"] = text
        return self._ask(conv, "eq_serv_nuevo_dur", f"¿Cuántos minutos dura *{text}*?")

    def _text_eq_serv_nuevo_dur(self, conv, text: str) -> list[Reply]:
        value = _parse_int(text)
        if not value or not 5 <= value <= 600:
            return [Reply("Escribe los minutos, ej. 60")]
        conv.data["new_dur"] = value
        return self._ask(conv, "eq_serv_nuevo_precio", "¿Cuánto cuesta? (ej. 45000)")

    def _text_eq_serv_nuevo_precio(self, conv, text: str) -> list[Reply]:
        value = _parse_int(text)
        if value is None:
            return [Reply("Escribe solo el número, ej. 45000")]
        service = Service(name=conv.data["new_name"], duration_min=conv.data["new_dur"], price=value, active=True)
        service.staff = workers(self.db)
        self.db.add(service)
        return self._done(
            conv,
            f"✅ Servicio *{service.name}* creado ({service.duration_min} min, {precio(value)}) y asignado a todo "
            "el equipo. Puedes quitárselo a alguien en 👥 Equipo y horarios.",
        )

    # ---------- equipo (dueña)

    def _screen_eq_equipo(self, conv, me) -> Screen:
        staff = self.db.scalars(select(Staff).order_by(Staff.active.desc(), Staff.name)).all()
        options = [
            Option(f"tr_{s.id}", s.name, f"{'activa' if s.active else 'inactiva'} · {s.phone or 'sin celular'}")
            for s in staff
        ]
        return Screen("👥 Equipo. Toca una persona para editarla:", options, "Ver equipo",
                      extra=[Option("tr_nueva", "➕ Agregar trabajadora")])

    def _on_eq_equipo(self, conv, me, choice: str) -> list[Reply]:
        if choice == "tr_nueva":
            return self._ask(conv, "eq_nueva_nombre", "¿Cómo se llama la nueva trabajadora?")
        if not choice.startswith("tr_"):
            return [self._repeat(conv, me)]
        conv.data["staff_id"] = int(choice[3:])
        return [self._go(conv, me, "eq_trab_accion")]

    def _screen_eq_trab_accion(self, conv, me) -> Screen:
        s = self.db.get(Staff, conv.data["staff_id"])
        services = ", ".join(sv.name for sv in s.services) or "ninguno"
        text = (
            f"👩 *{s.name}* ({'dueña' if s.role == DUENA else 'trabajadora'}, {'activa' if s.active else 'inactiva'})\n"
            f"📱 {s.phone or 'sin celular'}\n\n🕘 *Horario*\n{schedule_text(s)}\n\n💅 *Servicios:* {services}"
        )
        options = [
            Option("a_horario", "🕘 Cambiar horario"),
            Option("a_servicios", "💅 Servicios que hace"),
            Option("a_tel", "📱 Cambiar celular"),
            Option("a_toggle", "⛔ Desactivar" if s.active else "✅ Activar"),
        ]
        return Screen(text, options, "Ver opciones")

    def _on_eq_trab_accion(self, conv, me, choice: str) -> list[Reply]:
        s = self.db.get(Staff, conv.data["staff_id"])
        if choice == "a_horario":
            return self._ask(conv, "eq_trab_horario", f"Horario actual de {s.name}:\n{schedule_text(s)}\n\n{SCHEDULE_HELP}")
        if choice == "a_servicios":
            return [self._go(conv, me, "eq_trab_servicios")]
        if choice == "a_tel":
            return self._ask(conv, "eq_trab_tel", f"Escribe el nuevo celular de {s.name} (ej. 300 123 4567)")
        if choice == "a_toggle":
            if s.id == self.me.id:
                return self._done(conv, "No puedes desactivarte a ti misma 🙃")
            s.active = not s.active
            return self._done(conv, f"Listo: {s.name} quedó {'activa ✅' if s.active else 'inactiva ⛔ (ya no recibe citas)'}.")
        return [self._repeat(conv, me)]

    def _screen_eq_trab_servicios(self, conv, me) -> Screen:
        s = self.db.get(Staff, conv.data["staff_id"])
        mine = {sv.id for sv in s.services}
        options = [
            Option(f"sw_{sv.id}", f"{'✅' if sv.id in mine else '⬜'} {sv.name}")
            for sv in self.db.scalars(select(Service).where(Service.active).order_by(Service.name))
        ]
        return Screen(f"Servicios de *{s.name}*. Toca uno para ponerlo o quitarlo:", options, "Ver servicios",
                      extra=[Option("sw_listo", "👍 Listo")])

    def _on_eq_trab_servicios(self, conv, me, choice: str) -> list[Reply]:
        s = self.db.get(Staff, conv.data["staff_id"])
        if choice == "sw_listo":
            return self._done(conv, f"💅 Servicios de {s.name}: {', '.join(sv.name for sv in s.services) or 'ninguno'}.")
        service = self.db.get(Service, int(choice[3:])) if choice.startswith("sw_") else None
        if service is None:
            return [self._repeat(conv, me)]
        if service in s.services:
            s.services.remove(service)
        else:
            s.services.append(service)
        return [self._show(conv, me, "eq_trab_servicios")]

    def _set_hours(self, staff: Staff, text: str) -> str | None:
        parsed = parse_schedule(text)
        if not parsed:
            return None
        staff.hours = [WorkingHours(weekday=d, start=a, end=b) for d, a, b in parsed]
        self.db.flush()
        return schedule_text(staff)

    def _text_eq_trab_horario(self, conv, text: str) -> list[Reply]:
        s = self.db.get(Staff, conv.data["staff_id"])
        summary = self._set_hours(s, text)
        if summary is None:
            return [Reply(f"No entendí el horario 🤔\n\n{SCHEDULE_HELP}")]
        return self._done(conv, f"🕘 Nuevo horario de {s.name}:\n{summary}")

    def _phone_taken(self, phone: str, staff_id: int | None = None) -> bool:
        other = self.db.scalar(select(Staff).where(Staff.phone == phone))
        return other is not None and other.id != staff_id

    def _text_eq_trab_tel(self, conv, text: str) -> list[Reply]:
        phone = parse_co_phone(text)
        if not phone:
            return [Reply("Ese número no parece válido 🤔 Escríbelo así: 300 123 4567")]
        if self._phone_taken(phone, conv.data["staff_id"]):
            return [Reply("Ese celular ya es de otra persona del equipo.")]
        s = self.db.get(Staff, conv.data["staff_id"])
        s.phone = phone
        return self._done(conv, f"📱 Listo, {s.name} ahora entra al menú desde el {phone}.")

    def _text_eq_nueva_nombre(self, conv, text: str) -> list[Reply]:
        name = clean_name(text) or (text.strip().title() if 2 <= len(text.strip()) <= 60 else None)
        if not name:
            return [Reply("Escribe el nombre, por favor.")]
        conv.data["new_name"] = name
        return self._ask(conv, "eq_nueva_tel", f"¿Cuál es el celular de {name}? (ej. 300 123 4567)\n"
                                               "Con ese número va a entrar a su menú.")

    def _text_eq_nueva_tel(self, conv, text: str) -> list[Reply]:
        phone = parse_co_phone(text)
        if not phone:
            return [Reply("Ese número no parece válido 🤔 Escríbelo así: 300 123 4567")]
        if self._phone_taken(phone):
            return [Reply("Ese celular ya es de otra persona del equipo.")]
        conv.data["new_phone"] = phone
        return self._ask(conv, "eq_nueva_horario", f"¿Qué horario tiene {conv.data['new_name']}?\n\n{SCHEDULE_HELP}")

    def _text_eq_nueva_horario(self, conv, text: str) -> list[Reply]:
        if not parse_schedule(text):
            return [Reply(f"No entendí el horario 🤔\n\n{SCHEDULE_HELP}")]
        staff = Staff(name=conv.data["new_name"], phone=conv.data["new_phone"], role=TRABAJADORA, active=True)
        staff.services = list(self.db.scalars(select(Service).where(Service.active)))
        self.db.add(staff)
        summary = self._set_hours(staff, text)
        return self._done(
            conv,
            f"✅ *{staff.name}* quedó en el equipo.\n🕘 {summary}\n💅 Hace todos los servicios (puedes ajustarlo en "
            "👥 Equipo y horarios).\n\nYa puede escribirle al bot desde su celular para ver su menú.",
        )
