"""Simulador en la terminal: prueba el bot sin WhatsApp.

    python -m app.channels.console
    python -m app.channels.console --telefono 573001112233 --nombre "María"

Con el celular de una trabajadora o de ADMIN_PHONES verás el menú del equipo:
    python -m app.channels.console --telefono 573000000001     # Ana (datos de ejemplo)
"""

from __future__ import annotations

import argparse

from app.bot.engine import process_incoming
from app.bot.messages import Incoming, Reply
from app.db import init_db, session_scope


def render(reply: Reply) -> str:
    lines = [reply.text.replace("*", "")]
    for i, opt in enumerate(reply.options, 1):
        desc = f"  ({opt.description})" if opt.description else ""
        lines.append(f"   {i}. {opt.title}{desc}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Chatea con el bot desde la terminal")
    parser.add_argument("--telefono", default="573000000000")
    parser.add_argument("--nombre", default=None, help="nombre del perfil de WhatsApp (opcional)")
    args = parser.parse_args()

    init_db()
    print("💬 Simulador del bot. Escribe tus mensajes (número o texto). Ctrl+C para salir.\n")
    try:
        while True:
            text = input("Tú: ").strip()
            if not text:
                continue
            with session_scope() as db:
                inc = Incoming(phone=args.telefono, text=text, name=args.nombre, channel="console")
                replies = process_incoming(db, inc)
            if not replies:
                print("Bot: (en pausa: atiende una persona del equipo)\n")
                continue
            for reply in replies:
                if reply.to and reply.to != args.telefono:
                    print(f"   📨 [mensaje enviado a {reply.to}]\n   {render(reply)}\n")
                else:
                    print(f"Bot: {render(reply)}\n")
    except (KeyboardInterrupt, EOFError):
        print("\n¡Chao! 👋")


if __name__ == "__main__":
    main()
