"""Mensajes independientes del canal.

El bot produce `Reply` (texto + opciones) y cada canal decide cómo dibujarlas:
WhatsApp usa botones (≤3 opciones) o listas (≤10); la consola las numera.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Option:
    id: str
    title: str
    description: str | None = None


@dataclass
class Reply:
    text: str
    options: list[Option] = field(default_factory=list)
    button: str = "Ver opciones"  # texto del botón que abre la lista en WhatsApp
    footer: str | None = None
    to: str | None = None  # None = responder a quien escribió; si no, se envía a ese número (avisos)
    flow: dict | None = None  # calendario de WhatsApp: {"token", "cta", "screen", "data"}

    def as_log(self) -> str:
        if self.flow:
            return self.text + f"\n  [{self.flow.get('cta', 'Abrir')}]"
        if not self.options:
            return self.text
        return self.text + "\n" + "\n".join(f"  [{o.title}]" for o in self.options)


@dataclass
class Incoming:
    phone: str
    text: str = ""
    option_id: str | None = None  # id de la opción elegida en un botón/lista
    name: str | None = None  # nombre del perfil de WhatsApp
    message_id: str | None = None
    kind: str = "text"  # text | interactive | flow | image | audio | ...
    channel: str = "whatsapp"  # whatsapp | console (la consola no puede abrir calendarios)
    flow_data: dict | None = None  # respuesta de un calendario terminado
