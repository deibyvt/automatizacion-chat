"""Panel de administración: agenda, clientes, conversaciones, trabajadoras y servicios."""

from __future__ import annotations

import secrets
from datetime import date, datetime, time, timedelta
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.availability import available_slots, work_blocks
from app.booking import BookingError, book_manual, get_or_create_client, normalize_phone
from app.channels.whatsapp import whatsapp
from app.config import now_local, settings
from app.db import get_db
from app.formatting import dia_corto, dia_largo, hora, precio
from app.models import (
    CANCELADA,
    DIAS_SEMANA,
    ESTADOS_CITA,
    Appointment,
    Client,
    Conversation,
    Message,
    Service,
    Staff,
    TimeOff,
    WorkingHours,
)

BASE_DIR = Path(__file__).parent
STATIC_DIR = BASE_DIR / "static"

templates = Jinja2Templates(directory=BASE_DIR / "templates")
templates.env.filters.update(hora=hora, dia_largo=dia_largo, dia_corto=dia_corto, precio=precio)
templates.env.globals.update(settings=settings, DIAS_SEMANA=DIAS_SEMANA, ESTADOS_CITA=ESTADOS_CITA)

security = HTTPBasic()


def require_admin(credentials: HTTPBasicCredentials = Depends(security)) -> str:
    if not settings.admin_password:
        raise HTTPException(503, "Configura ADMIN_PASSWORD en el archivo .env para usar el panel.")
    user_ok = secrets.compare_digest(credentials.username.encode(), settings.admin_user.encode())
    pass_ok = secrets.compare_digest(credentials.password.encode(), settings.admin_password.encode())
    if not (user_ok and pass_ok):
        raise HTTPException(401, "Usuario o clave incorrectos", headers={"WWW-Authenticate": "Basic"})
    return credentials.username


router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])


# ---------------------------------------------------------------- utilidades


def render(request: Request, db: Session, name: str, **context):
    pending = db.scalar(
        select(func.count()).select_from(Conversation).where(
            Conversation.state == "humano", Conversation.human_until > now_local()
        )
    )
    context.update(
        msg=request.query_params.get("msg"),
        err=context.get("err") or request.query_params.get("err"),
        pending_humans=pending,
        today=now_local().date(),
    )
    return templates.TemplateResponse(request, name, context)


def redirect(url: str, msg: str | None = None, err: str | None = None) -> RedirectResponse:
    sep = "&" if "?" in url else "?"
    if msg:
        url += f"{sep}msg={quote(msg)}"
    elif err:
        url += f"{sep}err={quote(err)}"
    return RedirectResponse(url, status_code=303)


def parse_date(value: str | None, default: date) -> date:
    try:
        return date.fromisoformat(value) if value else default
    except ValueError:
        return default


def parse_time(value: str | None) -> time | None:
    try:
        return time.fromisoformat(value) if value else None
    except ValueError:
        return None


def get_or_404(db: Session, model, key):
    obj = db.get(model, key)
    if obj is None:
        raise HTTPException(404, "No encontrado")
    return obj


# ---------------------------------------------------------------- agenda


@router.get("")
def admin_home():
    return RedirectResponse("/admin/agenda")


@router.get("/agenda")
def agenda(request: Request, fecha: str | None = None, db: Session = Depends(get_db)):
    day = parse_date(fecha, now_local().date())
    start = datetime.combine(day, time.min)
    end = start + timedelta(days=1)

    appts = list(
        db.scalars(
            select(Appointment).where(Appointment.start >= start, Appointment.start < end).order_by(Appointment.start)
        )
    )
    staff_ids_with_appts = {a.staff_id for a in appts}
    staff = [
        s
        for s in db.scalars(select(Staff).order_by(Staff.name))
        if s.active or s.id in staff_ids_with_appts
    ]
    offs = list(
        db.scalars(select(TimeOff).where(TimeOff.start < end, TimeOff.end > start).order_by(TimeOff.start))
    )
    columns = [
        {
            "staff": s,
            "blocks": work_blocks(s, day),
            "appts": [a for a in appts if a.staff_id == s.id],
            "offs": [o for o in offs if o.staff_id == s.id],
        }
        for s in staff
    ]
    active = [a for a in appts if a.status != CANCELADA]
    return render(
        request,
        db,
        "agenda.html",
        day=day,
        prev_day=day - timedelta(days=1),
        next_day=day + timedelta(days=1),
        columns=columns,
        total=len(active),
        ingresos=sum(a.service.price for a in active),
    )


@router.post("/citas/{appt_id}/estado")
async def cambiar_estado(appt_id: int, request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    appt = get_or_404(db, Appointment, appt_id)
    estado = str(form.get("estado", ""))
    if estado not in ESTADOS_CITA:
        raise HTTPException(400, "Estado inválido")
    appt.status = estado
    appt.cancelled_at = now_local() if estado == CANCELADA else None
    db.commit()
    back = str(form.get("volver") or "")
    if not back.startswith("/admin/"):
        back = f"/admin/agenda?fecha={appt.start.date().isoformat()}"
    return redirect(back, msg=f"Cita de {appt.client.name or appt.client.phone} marcada como {estado}")


@router.get("/citas/nueva")
def nueva_cita_form(
    request: Request, fecha: str | None = None, telefono: str | None = None, db: Session = Depends(get_db)
):
    client = db.scalar(select(Client).where(Client.phone == normalize_phone(telefono))) if telefono else None
    values = {
        "telefono": telefono or "",
        "nombre": client.name if client else "",
        "fecha": parse_date(fecha, now_local().date()).isoformat(),
    }
    return _cita_form(request, db, values)


def _cita_form(request: Request, db: Session, values: dict, err: str | None = None):
    return render(
        request,
        db,
        "cita_nueva.html",
        values=values,
        err=err,
        services=list(db.scalars(select(Service).where(Service.active).order_by(Service.name))),
        staff=list(db.scalars(select(Staff).where(Staff.active).order_by(Staff.name))),
    )


@router.post("/citas/nueva")
async def nueva_cita(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    values = {k: str(v).strip() for k, v in form.items()}
    phone = normalize_phone(values.get("telefono", ""))
    day = parse_date(values.get("fecha"), now_local().date())
    start_time = parse_time(values.get("hora"))
    try:
        if len(phone) < 10:
            raise BookingError("Escribe el celular con indicativo, ej. 573001234567")
        if not start_time:
            raise BookingError("Elige la hora de la cita")
        client = get_or_create_client(db, phone)
        if values.get("nombre"):
            client.name = values["nombre"]
        appt = book_manual(
            db,
            client,
            int(values.get("servicio") or 0),
            int(values.get("trabajadora") or 0),
            datetime.combine(day, start_time),
            force=bool(values.get("forzar")),
            notes=values.get("notas"),
        )
    except (BookingError, ValueError) as exc:
        db.rollback()
        return _cita_form(request, db, values, err=str(exc))
    return redirect(f"/admin/agenda?fecha={day.isoformat()}", msg=f"Cita creada para {appt.client.name or phone}")


@router.get("/api/disponibilidad")
def api_disponibilidad(
    servicio: int, fecha: str, trabajadora: int | None = None, db: Session = Depends(get_db)
):
    day = parse_date(fecha, now_local().date())
    slots = available_slots(db, servicio, day, trabajadora or None)
    names = {s.id: s.name for s in db.scalars(select(Staff))}
    return JSONResponse(
        [
            {"hora": s.start.strftime("%H:%M"), "label": hora(s.start), "libres": [names[i] for i in s.staff_ids]}
            for s in slots
        ]
    )


# ---------------------------------------------------------------- clientes


@router.get("/clientes")
def clientes(request: Request, q: str | None = None, db: Session = Depends(get_db)):
    last = func.max(Appointment.start)
    stmt = (
        select(Client, func.count(Appointment.id), last)
        .outerjoin(Appointment, and_(Appointment.client_id == Client.id, Appointment.status != CANCELADA))
        .group_by(Client.id)
        .order_by(last.desc().nulls_last(), Client.created_at.desc())
        .limit(300)
    )
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Client.name.ilike(like), Client.phone.ilike(like)))
    rows = db.execute(stmt).all()
    return render(request, db, "clientes.html", rows=rows, q=q or "", now=now_local())


@router.get("/clientes/{client_id}")
def cliente(request: Request, client_id: int, db: Session = Depends(get_db)):
    client = get_or_404(db, Client, client_id)
    messages = list(
        db.scalars(select(Message).where(Message.phone == client.phone).order_by(Message.id.desc()).limit(30))
    )[::-1]
    return render(request, db, "cliente.html", client=client, messages=messages, now=now_local())


@router.post("/clientes/{client_id}")
async def cliente_guardar(client_id: int, request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    client = get_or_404(db, Client, client_id)
    client.name = str(form.get("nombre", "")).strip() or None
    client.notes = str(form.get("notas", "")).strip() or None
    db.commit()
    return redirect(f"/admin/clientes/{client_id}", msg="Cliente actualizada")


# ---------------------------------------------------------------- conversaciones


@router.get("/conversaciones")
def conversaciones(request: Request, db: Session = Depends(get_db)):
    now = now_local()
    convs = list(db.scalars(select(Conversation).order_by(Conversation.updated_at.desc()).limit(100)))
    clients = {c.phone: c for c in db.scalars(select(Client).where(Client.phone.in_([c.phone for c in convs])))}
    waiting = [c for c in convs if c.state == "humano" and c.human_until and c.human_until > now]
    others = [c for c in convs if c not in waiting]
    return render(request, db, "conversaciones.html", waiting=waiting, others=others, clients=clients, now=now)


@router.get("/conversaciones/{phone}")
def conversacion(request: Request, phone: str, db: Session = Depends(get_db)):
    conv = get_or_404(db, Conversation, phone)
    client = db.scalar(select(Client).where(Client.phone == phone))
    messages = list(
        db.scalars(select(Message).where(Message.phone == phone).order_by(Message.id.desc()).limit(100))
    )[::-1]
    paused = conv.state == "humano" and conv.human_until and conv.human_until > now_local()
    return render(request, db, "conversacion.html", conv=conv, client=client, messages=messages, paused=paused)


@router.post("/conversaciones/{phone}/responder")
async def conversacion_responder(phone: str, request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    text = str(form.get("texto", "")).strip()
    conv = get_or_404(db, Conversation, phone)
    if not text:
        return redirect(f"/admin/conversaciones/{phone}", err="Escribe un mensaje")
    if not whatsapp.configured:
        return redirect(f"/admin/conversaciones/{phone}", err="WhatsApp no está configurado en el .env")
    try:
        whatsapp.send_text(phone, text)
    except Exception as exc:  # p. ej. pasaron más de 24 h desde el último mensaje de la clienta
        return redirect(f"/admin/conversaciones/{phone}", err=f"No se pudo enviar: {exc}")
    now = now_local()
    db.add(Message(phone=phone, direction="out", text=f"👩‍💼 {text}", created_at=now))
    conv.state = "humano"  # mientras responde una persona, el bot se queda callado
    conv.human_until = now + timedelta(hours=settings.human_handoff_hours)
    db.commit()
    return redirect(f"/admin/conversaciones/{phone}", msg="Mensaje enviado")


@router.post("/conversaciones/{phone}/bot")
def conversacion_bot(phone: str, db: Session = Depends(get_db)):
    conv = get_or_404(db, Conversation, phone)
    conv.state = "inicio"
    conv.human_until = None
    conv.data = {}
    db.commit()
    return redirect(f"/admin/conversaciones/{phone}", msg="El bot vuelve a responder en esta conversación")


@router.post("/conversaciones/{phone}/pausar")
def conversacion_pausar(phone: str, db: Session = Depends(get_db)):
    conv = get_or_404(db, Conversation, phone)
    conv.state = "humano"
    conv.human_until = now_local() + timedelta(hours=settings.human_handoff_hours)
    db.commit()
    return redirect(f"/admin/conversaciones/{phone}", msg=f"Bot en pausa por {settings.human_handoff_hours} horas")


# ---------------------------------------------------------------- trabajadoras


@router.get("/trabajadoras")
def trabajadoras(request: Request, db: Session = Depends(get_db)):
    staff = list(db.scalars(select(Staff).order_by(Staff.active.desc(), Staff.name)))
    return render(request, db, "trabajadoras.html", staff=staff)


@router.post("/trabajadoras")
async def trabajadora_crear(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    name = str(form.get("nombre", "")).strip()
    if not name:
        return redirect("/admin/trabajadoras", err="Escribe el nombre")
    staff = Staff(name=name, phone=str(form.get("telefono", "")).strip() or None, active=True)
    staff.services = list(db.scalars(select(Service).where(Service.active)))
    for weekday in range(5):  # horario inicial lunes a viernes; se ajusta en la ficha
        staff.hours.append(WorkingHours(weekday=weekday, start=time(9), end=time(18)))
    db.add(staff)
    db.commit()
    return redirect(f"/admin/trabajadoras/{staff.id}", msg="Trabajadora creada. Ajusta su horario y servicios.")


@router.get("/trabajadoras/{staff_id}")
def trabajadora(request: Request, staff_id: int, db: Session = Depends(get_db)):
    staff = get_or_404(db, Staff, staff_id)
    grid = {d: [h for h in staff.hours if h.weekday == d] for d in range(7)}
    now = now_local()
    return render(
        request,
        db,
        "trabajadora.html",
        staff=staff,
        grid=grid,
        services=list(db.scalars(select(Service).order_by(Service.name))),
        offs=[o for o in staff.time_off if o.end >= now],
    )


@router.post("/trabajadoras/{staff_id}")
async def trabajadora_guardar(staff_id: int, request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    staff = get_or_404(db, Staff, staff_id)
    staff.name = str(form.get("nombre", "")).strip() or staff.name
    staff.phone = str(form.get("telefono", "")).strip() or None
    staff.active = form.get("activa") == "on"
    service_ids = {int(v) for v in form.getlist("servicios")}
    staff.services = list(db.scalars(select(Service).where(Service.id.in_(service_ids))))

    new_hours = []
    for d in range(7):
        for b in (1, 2):
            start, end = parse_time(form.get(f"d{d}_b{b}_ini")), parse_time(form.get(f"d{d}_b{b}_fin"))
            if start and end:
                if end <= start:
                    return redirect(
                        f"/admin/trabajadoras/{staff_id}", err=f"{DIAS_SEMANA[d]}: la hora final debe ser mayor"
                    )
                new_hours.append(WorkingHours(weekday=d, start=start, end=end))
    staff.hours = new_hours
    db.commit()
    return redirect(f"/admin/trabajadoras/{staff_id}", msg="Cambios guardados")


@router.post("/trabajadoras/{staff_id}/bloqueos")
async def bloqueo_crear(staff_id: int, request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    staff = get_or_404(db, Staff, staff_id)
    try:
        start = datetime.fromisoformat(str(form.get("inicio")))
        end = datetime.fromisoformat(str(form.get("fin")))
    except ValueError:
        return redirect(f"/admin/trabajadoras/{staff_id}", err="Fechas inválidas")
    if end <= start:
        return redirect(f"/admin/trabajadoras/{staff_id}", err="El fin debe ser posterior al inicio")
    db.add(TimeOff(staff_id=staff.id, start=start, end=end, reason=str(form.get("motivo", "")).strip() or None))
    db.commit()
    overlapping = db.scalar(
        select(func.count()).select_from(Appointment).where(
            Appointment.staff_id == staff.id,
            Appointment.status != CANCELADA,
            Appointment.start < end,
            Appointment.end > start,
        )
    )
    msg = "Bloqueo agregado"
    if overlapping:
        msg += f". Ojo: hay {overlapping} cita(s) en ese rango; revísalas en la agenda"
    return redirect(f"/admin/trabajadoras/{staff_id}", msg=msg)


@router.post("/bloqueos/{off_id}/eliminar")
def bloqueo_eliminar(off_id: int, db: Session = Depends(get_db)):
    off = get_or_404(db, TimeOff, off_id)
    staff_id = off.staff_id
    db.delete(off)
    db.commit()
    return redirect(f"/admin/trabajadoras/{staff_id}", msg="Bloqueo eliminado")


# ---------------------------------------------------------------- servicios


@router.get("/servicios")
def servicios(request: Request, db: Session = Depends(get_db)):
    return render(
        request,
        db,
        "servicios.html",
        services=list(db.scalars(select(Service).order_by(Service.active.desc(), Service.name))),
        staff=list(db.scalars(select(Staff).where(Staff.active).order_by(Staff.name))),
    )


async def _service_from_form(request: Request, db: Session, service: Service) -> str | None:
    form = await request.form()
    name = str(form.get("nombre", "")).strip()
    try:
        duration = int(form.get("duracion") or 0)
        price = int(str(form.get("precio") or "0").replace(".", "").replace(",", "").replace("$", ""))
    except ValueError:
        return "Duración y precio deben ser números"
    if not name or duration <= 0:
        return "Nombre y duración son obligatorios"
    service.name = name
    service.duration_min = duration
    service.price = price
    service.description = str(form.get("descripcion", "")).strip() or None
    service.active = form.get("activo") == "on"
    service.staff = list(db.scalars(select(Staff).where(Staff.id.in_([int(v) for v in form.getlist("trabajadoras")]))))
    return None


@router.post("/servicios")
async def servicio_crear(request: Request, db: Session = Depends(get_db)):
    service = Service()
    if err := await _service_from_form(request, db, service):
        return redirect("/admin/servicios", err=err)
    db.add(service)
    db.commit()
    return redirect("/admin/servicios", msg=f"Servicio “{service.name}” creado")


@router.get("/servicios/{service_id}")
def servicio(request: Request, service_id: int, db: Session = Depends(get_db)):
    return render(
        request,
        db,
        "servicio.html",
        service=get_or_404(db, Service, service_id),
        staff=list(db.scalars(select(Staff).order_by(Staff.name))),
    )


@router.post("/servicios/{service_id}")
async def servicio_guardar(service_id: int, request: Request, db: Session = Depends(get_db)):
    service = get_or_404(db, Service, service_id)
    if err := await _service_from_form(request, db, service):
        db.rollback()
        return redirect(f"/admin/servicios/{service_id}", err=err)
    db.commit()
    return redirect("/admin/servicios", msg="Servicio actualizado")
