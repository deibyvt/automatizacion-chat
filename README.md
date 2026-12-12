# 💅 Bot de citas por WhatsApp (spa de uñas)

Asistente de WhatsApp para agendar citas, con **disponibilidad según el horario de cada trabajadora** y un **panel web** que centraliza clientes, agenda y conversaciones.

Hecho en **Python** (FastAPI + SQLite), sin n8n ni otras plataformas de pago: se conecta directo a la **WhatsApp Cloud API de Meta**. El bot funciona con menús y botones (sin IA), así que tampoco hay costo por uso de modelos.

## Qué hace

**Para las clientas (WhatsApp)**
- Se registra el nombre la primera vez que escriben.
- 📅 Agendar: servicio → profesional (o "sin preferencia") → día → hora → confirmación.
- 🗓️ Ver sus próximas citas y ❌ cancelarlas (hasta X horas antes).
- 💅 Servicios y precios, 📍 ubicación y horario.
- 🙋 Hablar con una persona: el bot se pausa en esa conversación.
- Se puede tocar los botones/listas o escribir ("1", "acrílicas", "mañana", "3pm", "sí").

**Para el spa (panel en `/admin`)**
- **Agenda del día** por trabajadora: marcar atendida, no vino o cancelada; ingresos estimados.
- **Nueva cita** manual con sugerencia de horarios libres (y opción de forzar fuera de horario).
- **Clientes**: historial de citas, notas internas y mensajes.
- **Conversaciones**: quién está esperando a una persona, responder desde el panel y devolver al bot.
- **Trabajadoras**: horario semanal (dos bloques por día, ej. mañana y tarde), servicios que hace y bloqueos (vacaciones, permisos).
- **Servicios**: duración, precio y quién los hace.

**Reglas de disponibilidad**: una hora se ofrece si la trabajadora hace ese servicio, trabaja ese día, el servicio cabe completo en su bloque, no se cruza con otra cita ni con un bloqueo, y respeta la anticipación mínima. Con "sin preferencia" se asigna a la que tenga menos citas ese día.

## Inicio rápido (en tu computador)

Requisitos: Python 3.11 o superior.

```bash
git clone https://github.com/deibyvt/automatizacion-chat.git
```

```bash
cd automatizacion-chat
```

```bash
python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements-dev.txt
```

```bash
cp .env.example .env
```

Edita `.env` (como mínimo `BUSINESS_NAME`, `BUSINESS_INFO` y `ADMIN_PASSWORD`). Luego carga datos de ejemplo (3 trabajadoras y 6 servicios, editables desde el panel):

```bash
python -m app.seed
```

### Probar el bot sin WhatsApp

```bash
python -m app.channels.console
```

Chateas en la terminal como si fueras una clienta. Las citas quedan en la misma base que usa el panel.

### Abrir el panel

```bash
uvicorn app.main:app --reload
```

Entra a <http://localhost:8000/admin> con `ADMIN_USER` / `ADMIN_PASSWORD` del `.env`.

### Pruebas automáticas

```bash
pytest
```

## Conectar WhatsApp (Cloud API de Meta)

1. Entra a <https://developers.facebook.com>, crea una app de tipo **Business** y agrégale el producto **WhatsApp**.
2. En **WhatsApp → Configuración de la API** copia el **Phone number ID** → `WHATSAPP_PHONE_NUMBER_ID`.
3. Para producción crea un **usuario del sistema** en el Business Manager con un **token permanente** con permisos `whatsapp_business_messaging` y `whatsapp_business_management` → `WHATSAPP_TOKEN`. (El token temporal de la consola sirve para probar, pero vence en 24 h.)
4. En **Configuración de la app → Básica** copia la **Clave secreta de la app** → `WHATSAPP_APP_SECRET` (sirve para verificar que los webhooks vienen de Meta).
5. Inventa un texto cualquiera para `WHATSAPP_VERIFY_TOKEN`.
6. En **WhatsApp → Configuración → Webhook** pon la URL `https://TU-DOMINIO/webhook` y el mismo verify token. Suscríbete al campo **messages**.
7. Agrega el número real del spa (no puede estar registrado al mismo tiempo en la app normal de WhatsApp, salvo que Meta te habilite la *coexistencia*).

Para probar desde tu computador necesitas una URL pública que apunte a `localhost:8000`, por ejemplo con Cloudflare Tunnel (gratis):

```bash
cloudflared tunnel --url http://localhost:8000
```

### ¿Cuánto cuesta WhatsApp?

Meta cobra por **mensajes de plantilla** (los que la empresa envía por iniciativa propia, como recordatorios o promociones). Las **respuestas dentro de las 24 h** siguientes al mensaje de la clienta no se cobran, y ese es todo el flujo de este bot. Revisa la tabla vigente de precios de Meta para Colombia antes de agregar recordatorios.

## Dónde dejarlo corriendo

El bot necesita estar encendido 24/7 con una URL `https` pública. Opciones de bajo costo:

| Opción | Costo | Comentario |
|---|---|---|
| Un PC o mini-PC en el spa + Cloudflare Tunnel | Gratis | Lo más barato; depende de la luz e internet del local. |
| VPS (Hetzner, DigitalOcean, Contabo…) | ~USD 4–6/mes | Lo más estable. Usa el `Dockerfile`. |
| Oracle Cloud "Always Free" | Gratis | Máquina virtual gratuita; requiere más configuración. |
| Render / Railway | Gratis o bajo | Su disco no es permanente: usa PostgreSQL (`DATABASE_URL`) con Neon o Supabase. |

Con Docker:

```bash
docker build -t bot-spa . && docker run -d --env-file .env -p 8000:8000 -v bot-spa-data:/app/data bot-spa
```

> **Respaldo**: con SQLite toda la información está en `data/spa.db`. Copia ese archivo con frecuencia.

## Configuración (`.env`)

| Variable | Por defecto | Qué hace |
|---|---|---|
| `SLOT_MINUTES` | 30 | Cada cuánto se ofrece una hora (9:00, 9:30…). |
| `BOOKING_DAYS_AHEAD` | 14 | Hasta cuántos días adelante se puede agendar. |
| `MIN_LEAD_MINUTES` | 60 | Anticipación mínima para agendar. |
| `CANCEL_MIN_HOURS` | 3 | La clienta puede cancelar por WhatsApp hasta X horas antes. |
| `SESSION_TIMEOUT_MINUTES` | 30 | Tras este tiempo sin responder, la conversación vuelve al menú. |
| `HUMAN_HANDOFF_HOURS` | 12 | Cuánto se pausa el bot cuando piden hablar con una persona. |
| `TIMEZONE` | America/Bogota | Zona horaria del negocio. |

## Estructura

```
app/
  main.py              # FastAPI: webhook de WhatsApp + panel
  config.py            # lee el .env
  models.py            # clientes, trabajadoras, horarios, bloqueos, servicios, citas, conversaciones
  availability.py      # cálculo de horarios libres
  booking.py           # agendar / cancelar (con bloqueo para evitar dobles reservas)
  bot/engine.py        # conversación (máquina de estados)
  bot/messages.py      # mensajes independientes del canal
  channels/whatsapp.py # Cloud API: webhook, firma, botones y listas
  channels/console.py  # simulador en la terminal
  admin/               # panel (rutas, plantillas y estilos)
  seed.py              # datos de ejemplo
tests/                 # pruebas (pytest)
```

El bot no depende de WhatsApp: produce mensajes con texto y opciones, y cada canal los dibuja. Agregar Telegram, Instagram o un chat web es escribir otro archivo en `channels/`.

## Próximos pasos sugeridos

- **Recordatorio** automático el día anterior (requiere una plantilla aprobada por Meta).
- Avisar a la trabajadora cuando le agendan o cancelan una cita.
- **Reprogramar** una cita sin cancelarla.
- Entender mensajes libres con IA (opcional; tiene costo por uso).
- Varias sedes / otros tipos de negocio (barbería, consultorio) con la misma base.

## Nota sobre Google Drive

Si clonas el proyecto dentro de una carpeta sincronizada (Google Drive, OneDrive, Dropbox), la sincronización puede dañar la carpeta `.git` y subir miles de archivos de `.venv`. Es mejor trabajar en una carpeta local (ej. `~/proyectos/automatizacion-chat`) y usar GitHub como respaldo.
