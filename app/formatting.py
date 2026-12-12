"""Formatos en español (fechas, horas, precios)."""

from __future__ import annotations

from datetime import date, datetime, time

DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
DIAS_CORTOS = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]
MESES = [
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
]


def hora(t: time | datetime) -> str:
    """3:30 pm"""
    h12 = t.hour % 12 or 12
    sufijo = "am" if t.hour < 12 else "pm"
    return f"{h12}:{t.minute:02d} {sufijo}"


def dia_corto(d: date | datetime) -> str:
    """Lun 15 dic"""
    return f"{DIAS_CORTOS[d.weekday()]} {d.day} {MESES[d.month - 1][:3]}"


def dia_largo(d: date | datetime) -> str:
    """lunes 15 de diciembre"""
    return f"{DIAS[d.weekday()]} {d.day} de {MESES[d.month - 1]}"


def dia_relativo(d: date, hoy: date) -> str:
    """Hoy · Lun 15 dic / Mañana · Mar 16 dic / Mié 17 dic"""
    delta = (d - hoy).days
    if delta == 0:
        return f"Hoy · {dia_corto(d)}"
    if delta == 1:
        return f"Mañana · {dia_corto(d)}"
    return dia_corto(d)


def precio(valor: int | None) -> str:
    """$45.000"""
    return "$" + f"{valor or 0:,.0f}".replace(",", ".")
