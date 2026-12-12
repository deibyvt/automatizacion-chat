# 💅 Bot de citas por WhatsApp (spa de uñas)

Asistente de WhatsApp para agendar citas, con **disponibilidad según el horario de cada trabajadora**. **Todo pasa dentro de WhatsApp**: las clientas agendan por ahí y el equipo (dueña y trabajadoras) maneja la agenda desde su propio chat con el bot. No hay página web ni otra app.

Hecho en **Python** (FastAPI + SQLite), sin n8n ni otras plataformas de pago: se conecta directo a la **WhatsApp Cloud API de Meta**. El bot funciona con menús y botones (sin IA), así que tampoco hay costo por uso de modelos.

## Qué hace

**Para las clientas (WhatsApp)**
- Se registra el nombre la primera vez que escriben.
- 📅 Agendar: servicio → profesional (o "sin preferencia") → **calendario de WhatsApp** (días sin cupo en gris → horarios libres → confirmar). Si el calendario no está configurado o la clienta escribe *lista*, se eligen día y hora con listas.
- 🗓️ Ver sus próximas citas y ❌ cancelarlas (hasta X horas antes).
- 💅 Servicios y precios, 📍 ubicación y horario.
- 🙋 Hablar con una persona: el bot se pausa en esa conversación.
- Se puede tocar los botones/listas o escribir ("1", "acrílicas", "mañana", "3pm", "sí").

**Para el equipo (también por WhatsApp)**

El bot reconoce el número que escribe. Si es de una trabajadora registrada o de la dueña (`ADMIN_PHONES`), muestra el menú del equipo en vez del de clientas.

| Trabajadora (ve solo lo suyo) | Dueña (ve todo el equipo) |
|---|---|
| 📋 Agenda de hoy, mañana u otro día | Lo mismo, con todas las trabajadoras y el total del día |
| ➕ Agendar a una clienta (llamadas, quien llega al local) | ➕ Agendar con cualquier trabajadora |
| ⛔ Bloquear horario (horas o día completo) y 🔓 quitar bloqueos | Bloquear a cualquiera (le llega un aviso) |
| ✅ Marcar atendida / no vino / cancelada | 🙋 Clientas esperando: chatear con ellas a través del bot |
| 🔔 Aviso cuando le agendan o le cancelan una cita | 💅 Servicios y precios: crear, cambiar precio o duración, activar/desactivar |
| | 👥 Equipo y horarios: agregar trabajadoras, horario escrito a mano (`lun-vie 9-13 y 14-19, sab 9-15`), servicios que hace, celular |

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

Edita `.env` (como mínimo `BUSINESS_NAME`, `BUSINESS_INFO` y `ADMIN_PHONES` con el celular de la dueña). Luego carga datos de ejemplo (3 trabajadoras y 6 servicios, editables desde el menú de administración):

```bash
python -m app.seed
```

### Probar el bot sin WhatsApp

```bash
python -m app.channels.console
```

Chateas en la terminal como si fueras una clienta. Para ver el menú del equipo usa el celular de una trabajadora de ejemplo o el de `ADMIN_PHONES`:

```bash
python -m app.channels.console --telefono 573000000001
```

```bash
python -m app.channels.console --telefono 573000000009
```

Los mensajes que el bot le mandaría a otra persona (avisos a trabajadoras, chat con la dueña) se muestran como `📨 [mensaje enviado a …]`.

### Levantar el servidor (webhook)

```bash
uvicorn app.main:app --reload
```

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

## Calendario nativo de WhatsApp (Flows)

Es opcional: sin `WHATSAPP_FLOW_ID` el bot usa listas para elegir el día. Con él, la clienta toca **Abrir calendario** y elige día y hora dentro de WhatsApp, sin salir del chat.

WhatsApp llama a `POST /flows` cada vez que la clienta toca un día, y Meta exige que eso vaya **cifrado**. Por eso hay que crear un par de llaves y registrar la pública. Se hace una sola vez:

```bash
python -m app.flows_setup llaves
```

```bash
python -m app.flows_setup registrar-llave
```

```bash
python -m app.flows_setup crear --url https://TU-DOMINIO/flows
```

El último comando imprime `WHATSAPP_FLOW_ID` para el `.env` (con `WHATSAPP_FLOW_MODE=draft` mientras pruebas). Necesita `WHATSAPP_WABA_ID` (WhatsApp Manager → Configuración de la cuenta). Cuando funcione:

```bash
python -m app.flows_setup publicar
```

Y cambia a `WHATSAPP_FLOW_MODE=published`.

- La llave privada queda en `data/flow_private.pem`: **no la compartas ni la subas a GitHub** (está en `.gitignore`).
- Si prefieres el editor visual de WhatsApp Manager, `python -m app.flows_setup json` guarda las pantallas en `data/calendario_flow.json` para pegarlas allá.
- `FLOW_JSON_VERSION` (por defecto `6.1`, la primera con calendario) se puede subir si Meta deja de aceptar esa versión.
- El simulador de la terminal no puede abrir calendarios: siempre usa listas.

### ¿Cuánto cuesta WhatsApp?

Meta cobra por **mensajes de plantilla** (los que la empresa envía por iniciativa propia, como recordatorios o promociones). Las **respuestas dentro de las 24 h** siguientes al último mensaje de esa persona no se cobran. Revisa la tabla vigente de precios de Meta para Colombia antes de agregar recordatorios.

Esto aplica también al equipo: los **avisos** a una trabajadora (cita nueva, cancelación, bloqueo) y a la dueña (clienta esperando) solo llegan si esa persona le escribió al bot en las últimas 24 h. Si no, el envío falla y queda en el log. Truco gratis: que cada una le escriba *hola* al bot al empezar el día. Más adelante se pueden pasar a plantillas para que lleguen siempre.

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
>
> **Cambios de estructura**: aún no hay migraciones. Si actualizas el código y cambió el modelo de datos, en desarrollo borra `data/spa.db` y vuelve a cargar los datos de ejemplo.

## Configuración (`.env`)

| Variable | Por defecto | Qué hace |
|---|---|---|
| `SLOT_MINUTES` | 30 | Cada cuánto se ofrece una hora (9:00, 9:30…). |
| `BOOKING_DAYS_AHEAD` | 14 | Hasta cuántos días adelante se puede agendar. |
| `MIN_LEAD_MINUTES` | 60 | Anticipación mínima para agendar. |
| `CANCEL_MIN_HOURS` | 3 | La clienta puede cancelar por WhatsApp hasta X horas antes. |
| `SESSION_TIMEOUT_MINUTES` | 30 | Tras este tiempo sin responder, la conversación vuelve al menú. |
| `HUMAN_HANDOFF_HOURS` | 12 | Cuánto se pausa el bot cuando piden hablar con una persona. |
| `ADMIN_PHONES` | — | Celular(es) de la dueña, separados por coma (ej. `573001234567`). Ven el menú de administración. |
| `TIMEZONE` | America/Bogota | Zona horaria del negocio. |

## Estructura

```
app/
  main.py              # FastAPI: webhook de WhatsApp
  config.py            # lee el .env
  models.py            # clientes, trabajadoras, horarios, bloqueos, servicios, citas, conversaciones
  availability.py      # cálculo de horarios libres
  booking.py           # agendar / cancelar (con bloqueo para evitar dobles reservas)
  bot/engine.py        # conversación con las clientas (máquina de estados)
  bot/team.py          # menú del equipo: trabajadoras y dueña
  flows.py             # calendario de WhatsApp: pantallas, respuestas y cifrado
  flows_setup.py       # script para registrar la llave y crear el calendario en Meta
  bot/messages.py      # mensajes independientes del canal
  channels/whatsapp.py # Cloud API: webhook, firma, botones y listas
  channels/console.py  # simulador en la terminal
  seed.py              # datos de ejemplo
tests/                 # pruebas (pytest)
```

El bot no depende de WhatsApp: produce mensajes con texto y opciones, y cada canal los dibuja. Agregar Telegram, Instagram o un chat web es escribir otro archivo en `channels/`.

## Próximos pasos

1. **Imagen de la agenda semanal** para el equipo.
2. **Recordatorios y avisos con plantillas** aprobadas por Meta (llegan aunque no hayan escrito en 24 h).
- **Reprogramar** una cita sin cancelarla.
- Entender mensajes libres con IA (opcional; tiene costo por uso).
- Varias sedes / otros tipos de negocio (barbería, consultorio) con la misma base.

## Nota sobre Google Drive

Si clonas el proyecto dentro de una carpeta sincronizada (Google Drive, OneDrive, Dropbox), la sincronización puede dañar la carpeta `.git` y subir miles de archivos de `.venv`. Es mejor trabajar en una carpeta local (ej. `~/proyectos/automatizacion-chat`) y usar GitHub como respaldo.
