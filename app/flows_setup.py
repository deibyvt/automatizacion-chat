"""Deja listo el calendario de WhatsApp (Flows) en Meta. Se corre una sola vez, en orden:

    python -m app.flows_setup llaves                                   # 1. crea data/flow_private.pem y flow_public.pem
    python -m app.flows_setup registrar-llave                          # 2. sube la llave pública a Meta
    python -m app.flows_setup crear --url https://TU-DOMINIO/flows     # 3. crea el Flow (borrador) -> WHATSAPP_FLOW_ID
    python -m app.flows_setup publicar                                 # 4. lo publica cuando ya lo probaste

Extra:
    python -m app.flows_setup json                                     # guarda el Flow en data/calendario_flow.json
                                                                       # (para pegarlo en el editor de WhatsApp Manager)
Necesita en el .env: WHATSAPP_TOKEN, WHATSAPP_PHONE_NUMBER_ID, WHATSAPP_WABA_ID (y luego WHATSAPP_FLOW_ID).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.config import settings
from app.flows import flow_json

GRAPH = "https://graph.facebook.com"


def _url(path: str) -> str:
    return f"{GRAPH}/{settings.whatsapp_api_version}/{path}"


def _headers() -> dict:
    if not settings.whatsapp_token:
        sys.exit("Falta WHATSAPP_TOKEN en el .env")
    return {"Authorization": f"Bearer {settings.whatsapp_token}"}


def _check(resp: httpx.Response) -> dict:
    if resp.status_code >= 400:
        sys.exit(f"Error de Meta {resp.status_code}: {resp.text}")
    return resp.json()


def cmd_llaves(_args) -> None:
    private_path = Path(settings.flow_private_key)
    if private_path.exists():
        sys.exit(f"Ya existe {private_path}. Bórrala tú si de verdad quieres generar otra.")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    password = settings.flow_private_key_password.encode()
    encryption = serialization.BestAvailableEncryption(password) if password else serialization.NoEncryption()
    private_path.parent.mkdir(parents=True, exist_ok=True)
    private_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, encryption)
    )
    private_path.chmod(0o600)
    public_path = private_path.with_name("flow_public.pem")
    public_path.write_bytes(
        key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    print(f"✅ Llave privada: {private_path} (no la compartas ni la subas a GitHub)")
    print(f"✅ Llave pública: {public_path}")


def cmd_registrar_llave(_args) -> None:
    public_path = Path(settings.flow_private_key).with_name("flow_public.pem")
    if not public_path.exists():
        sys.exit(f"No encuentro {public_path}. Corre primero: python -m app.flows_setup llaves")
    if not settings.whatsapp_phone_number_id:
        sys.exit("Falta WHATSAPP_PHONE_NUMBER_ID en el .env")
    resp = httpx.post(
        _url(f"{settings.whatsapp_phone_number_id}/whatsapp_business_encryption"),
        headers=_headers(),
        data={"business_public_key": public_path.read_text()},
        timeout=30,
    )
    _check(resp)
    print("✅ Llave pública registrada en Meta para este número.")


def cmd_crear(args) -> None:
    if not settings.whatsapp_waba_id:
        sys.exit("Falta WHATSAPP_WABA_ID en el .env (WhatsApp Manager > Configuración de la cuenta)")
    resp = httpx.post(
        _url(f"{settings.whatsapp_waba_id}/flows"),
        headers=_headers(),
        json={
            "name": args.nombre,
            "categories": ["APPOINTMENT_BOOKING"],
            "flow_json": json.dumps(flow_json()),
            "endpoint_uri": args.url,
        },
        timeout=30,
    )
    data = _check(resp)
    print(f"✅ Flow creado en borrador. Agrega al .env:\n\n   WHATSAPP_FLOW_ID={data.get('id')}\n   WHATSAPP_FLOW_MODE=draft\n")
    if data.get("validation_errors"):
        print("⚠️ Meta reportó errores de validación:\n" + json.dumps(data["validation_errors"], indent=2, ensure_ascii=False))
    print("Pruébalo escribiéndole al bot. Cuando funcione: python -m app.flows_setup publicar")


def cmd_publicar(_args) -> None:
    if not settings.whatsapp_flow_id:
        sys.exit("Falta WHATSAPP_FLOW_ID en el .env")
    _check(httpx.post(_url(f"{settings.whatsapp_flow_id}/publish"), headers=_headers(), timeout=30))
    print("✅ Flow publicado. Cambia en el .env: WHATSAPP_FLOW_MODE=published")


def cmd_json(_args) -> None:
    out = Path("data/calendario_flow.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(flow_json(), indent=2, ensure_ascii=False))
    print(f"✅ Guardado en {out}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Configura el calendario de WhatsApp (Flows)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("llaves").set_defaults(fn=cmd_llaves)
    sub.add_parser("registrar-llave").set_defaults(fn=cmd_registrar_llave)
    crear = sub.add_parser("crear")
    crear.add_argument("--url", required=True, help="URL pública del endpoint, ej. https://midominio.com/flows")
    crear.add_argument("--nombre", default="Calendario de citas")
    crear.set_defaults(fn=cmd_crear)
    sub.add_parser("publicar").set_defaults(fn=cmd_publicar)
    sub.add_parser("json").set_defaults(fn=cmd_json)
    args = parser.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
