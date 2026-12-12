"""Modelo de datos: clientes, trabajadoras, servicios, horarios y citas."""

from __future__ import annotations

from datetime import datetime, time

from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    ForeignKey,
    Index,
    String,
    Table,
    Text,
    Time,
)
from sqlalchemy.ext.mutable import MutableDict
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.config import now_local
from app.db import Base

# Estados de una cita
CONFIRMADA = "confirmada"
CANCELADA = "cancelada"
COMPLETADA = "completada"
NO_ASISTIO = "no_asistio"
ESTADOS_CITA = [CONFIRMADA, COMPLETADA, NO_ASISTIO, CANCELADA]

# Roles del equipo
TRABAJADORA = "trabajadora"
DUENA = "duena"

DIAS_SEMANA = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]


staff_services = Table(
    "staff_services",
    Base.metadata,
    Column("staff_id", ForeignKey("staff.id", ondelete="CASCADE"), primary_key=True),
    Column("service_id", ForeignKey("services.id", ondelete="CASCADE"), primary_key=True),
)


class Service(Base):
    """Servicio que ofrece el spa (manicure, pedicure, acrílicas...)."""

    __tablename__ = "services"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(60))
    duration_min: Mapped[int]
    price: Mapped[int] = mapped_column(default=0)  # en pesos
    description: Mapped[str | None] = mapped_column(String(200))
    active: Mapped[bool] = mapped_column(default=True)

    staff: Mapped[list[Staff]] = relationship(secondary=staff_services, back_populates="services")


class Staff(Base):
    """Trabajadora / profesional que atiende citas."""

    __tablename__ = "staff"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    phone: Mapped[str | None] = mapped_column(String(20), index=True)  # con este número entra al menú del equipo
    role: Mapped[str] = mapped_column(String(20), default=TRABAJADORA)  # trabajadora | duena
    active: Mapped[bool] = mapped_column(default=True)

    services: Mapped[list[Service]] = relationship(secondary=staff_services, back_populates="staff")
    hours: Mapped[list[WorkingHours]] = relationship(
        back_populates="staff",
        cascade="all, delete-orphan",
        order_by=lambda: [WorkingHours.weekday, WorkingHours.start],
    )
    time_off: Mapped[list[TimeOff]] = relationship(
        back_populates="staff", cascade="all, delete-orphan", order_by="TimeOff.start"
    )


class WorkingHours(Base):
    """Bloque de trabajo semanal. Puede haber varios por día (ej. mañana y tarde)."""

    __tablename__ = "working_hours"

    id: Mapped[int] = mapped_column(primary_key=True)
    staff_id: Mapped[int] = mapped_column(ForeignKey("staff.id", ondelete="CASCADE"))
    weekday: Mapped[int]  # 0 = lunes ... 6 = domingo
    start: Mapped[time] = mapped_column(Time)
    end: Mapped[time] = mapped_column(Time)

    staff: Mapped[Staff] = relationship(back_populates="hours")


class TimeOff(Base):
    """Bloqueo puntual: vacaciones, cita médica, almuerzo extendido, etc."""

    __tablename__ = "time_off"

    id: Mapped[int] = mapped_column(primary_key=True)
    staff_id: Mapped[int] = mapped_column(ForeignKey("staff.id", ondelete="CASCADE"))
    start: Mapped[datetime] = mapped_column(DateTime)
    end: Mapped[datetime] = mapped_column(DateTime)
    reason: Mapped[str | None] = mapped_column(String(120))

    staff: Mapped[Staff] = relationship(back_populates="time_off")


class Client(Base):
    __tablename__ = "clients"

    id: Mapped[int] = mapped_column(primary_key=True)
    phone: Mapped[str] = mapped_column(String(20), unique=True, index=True)  # formato WhatsApp: 573001234567
    name: Mapped[str | None] = mapped_column(String(80))
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)

    appointments: Mapped[list[Appointment]] = relationship(
        back_populates="client", order_by="Appointment.start.desc()"
    )


class Appointment(Base):
    __tablename__ = "appointments"
    __table_args__ = (Index("ix_appointments_staff_start", "staff_id", "start"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"))
    staff_id: Mapped[int] = mapped_column(ForeignKey("staff.id"))
    service_id: Mapped[int] = mapped_column(ForeignKey("services.id"))
    start: Mapped[datetime] = mapped_column(DateTime, index=True)
    end: Mapped[datetime] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(20), default=CONFIRMADA)
    source: Mapped[str] = mapped_column(String(20), default="whatsapp")  # whatsapp | admin
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime)

    client: Mapped[Client] = relationship(back_populates="appointments")
    staff: Mapped[Staff] = relationship()
    service: Mapped[Service] = relationship()


class Conversation(Base):
    """Estado de la conversación de cada número con el bot."""

    __tablename__ = "conversations"

    phone: Mapped[str] = mapped_column(String(20), primary_key=True)
    state: Mapped[str] = mapped_column(String(40), default="inicio")
    data: Mapped[dict] = mapped_column(MutableDict.as_mutable(JSON), default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    human_until: Mapped[datetime | None] = mapped_column(DateTime)  # bot en pausa hasta esta hora


class Message(Base):
    """Historial de mensajes (entrantes y salientes) para el chat de la dueña con una clienta."""

    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    phone: Mapped[str] = mapped_column(String(20), index=True)
    direction: Mapped[str] = mapped_column(String(3))  # "in" | "out"
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_local, index=True)


class ProcessedMessage(Base):
    """IDs de mensajes ya procesados: Meta reintenta webhooks y no queremos responder dos veces."""

    __tablename__ = "processed_messages"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
