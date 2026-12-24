# iClinic - AI Voice & Appointment Platform

An enterprise backend system for automated patient appointment scheduling, voice telephony workflows, and conversational AI booking.

---

## 🛠️ Technology Stack

* **Language**: Python 3.11+
* **Package Manager**: [uv](https://github.com/astral-sh/uv)
* **Web Framework**: [FastAPI](https://fastapi.tiangolo.com/)
* **ASGI Server**: [Uvicorn](https://www.uvicorn.org/)
* **ORM**: [SQLAlchemy 2.0 (Async)](https://docs.sqlalchemy.org/)
* **Database Driver**: [asyncpg](https://magicstack.github.io/asyncpg/)
* **Database**: PostgreSQL
* **Migrations**: [Alembic](https://alembic.sqlalchemy.org/)
* **Configuration**: [pydantic-settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/)

---

## 📁 Project Structure

```text
src/
├── main.py                          # Service application entrypoint
├── api/
│   ├── rest/                        # FastAPI REST API
│   │   ├── app.py                   # FastAPI application instance (CORS, error handling, metrics)
│   │   ├── dependencies.py          # Route dependencies (DBSessionDep, require_frontdesk login check)
│   │   └── routes/
│   │       ├── auth.py              # Front desk login (token) endpoints
│   │       ├── voice.py             # Outbound calls & Twilio voice webhooks
│   │       ├── voice_assistant.py   # Browser voice assistant (STT / TTS)
│   │       └── dashboard.py         # Patient chat & dashboard endpoints
│   └── middleware/
│       └── correlation.py           # Request / call correlation IDs
├── config/
│   └── settings.py                  # Environment & DB settings via Pydantic
├── constants/
│   └── enums.py                     # PostgreSQL Enum definitions
├── core/
│   ├── exceptions/                  # Domain exceptions (ClinicError, AppointmentServiceError, SlotUnavailableError)
│   ├── services/                    # Business services
│   │   ├── appointment_service.py        # Atomic book / reschedule / cancel
│   │   ├── auth_service.py               # Front desk login and signed session tokens
│   │   ├── conversation_turn_service.py  # Shared per-turn runner for chat, voice and calls
│   │   ├── confirmation_delivery.py      # SMS / email confirmations and front-desk alert, sent after the turn is saved
│   │   ├── llm_service.py                # Model access: one tool-calling agent model, backup models, failure handling
│   │   └── notification_service.py       # SMS / email confirmations and front-desk alerts
│   └── scheduler.py                 # Background jobs (outbound retries, call reconciliation, slot-hold cleanup)
├── control/
│   └── agents/                      # AI Voice & Chat Booking Agent
│       ├── graph.py                 # LangGraph workflow: gate -> agent
│       ├── state.py                 # Conversation state, rebuilt from the database every turn
│       ├── prompts.py               # The agent's instructions and the context it gets each turn
│       ├── toolbox.py               # The tools the model can call, and the safety rules each one enforces
│       ├── nodes/                   # gate (events, resets) and agent (the model's tool-calling loop)
│       └── tools/                   # Database actions: slots, booking, identity, registration, clinic directory
├── data/
│   ├── clients/
│   │   └── postgres.py              # Async SQLAlchemy engine & session factory
│   ├── models/postgres/             # SQLAlchemy ORM models (12 tables + mixins)
│   │   ├── base.py                  # AuditMixin (id, created_at, updated_at, created_by, updated_by)
│   │   ├── location.py              # Locations
│   │   ├── provider.py              # Healthcare Providers (Doctors)
│   │   ├── appointment_type.py      # Appointment Types & duration
│   │   ├── slot.py                  # Available / Held Schedule Slots
│   │   ├── patient.py               # Patient identity & contact details
│   │   ├── conversation.py          # Call / Chat conversations & state timelines
│   │   ├── outbound_call_request.py # Queued outbound call jobs
│   │   ├── outbound_call.py         # Outbound telephony call attempts
│   │   ├── appointment.py           # Booked Appointments
│   │   ├── appointment_cancellation.py # Cancellation audit log
│   │   ├── appointment_reschedule.py   # Reschedule audit log
│   │   └── notification.py          # Patient notifications (SMS / Email)
│   ├── repositories/                # Data access layer
│   ├── migrations/                  # Alembic migration environment and versions
│   └── seed.py                      # Clinic, doctor and patient seed data
├── handlers/
│   └── http_clients/                # External providers
│       ├── gemini_service.py        # Google Gemini LLM (retry, backup model)
│       ├── sarvam_service.py        # Speech-to-text, text-to-speech, translation
│       ├── twilio_service.py        # Telephony and SMS (Twilio)
│       └── audio_storage_service.py # Generated audio storage
├── observability/
│   ├── logging/                     # Logging setup (text or JSON via LOG_FORMAT) with request / call IDs
│   ├── context.py                   # Request and call context
│   └── metrics.py                   # Prometheus metrics
├── schemas/                         # Pydantic request schemas (auth, dashboard, calls, voice)
└── utils/                           # Shared helpers (appointment time, branch names, PII redaction, Tamil / Telugu short answers)
```

---

## 🤖 How the agent works

Every patient message goes through the same two steps, on every channel (chat, browser voice, phone call):

1. **gate** (code): resets what belongs to one turn and recognises system events (call connected, nothing heard).
2. **agent** (model): one model reads the whole message, decides what to do and calls **tools** in whatever order the conversation needs: verify or register the patient, look up the clinic, check their appointment, search and hold a time, ask for confirmation, book, reschedule, cancel, hand over to the front desk, end the conversation. It then writes the reply. There is no fixed script: it handles several requests in one sentence, changes of mind and questions at any point.

The model chooses; the **tools enforce the rules**, so a wrong choice is refused rather than carried out:

- Nothing about a patient works until their name and date of birth match (or they are registered); two failed checks go to the front desk, and the patient is never told which detail failed.
- A time can only be held if a search in this conversation offered it.
- A booking, change or cancellation is written only if the *previous* turn recorded a yes/no question for it, the patient's own words in the current message contain the consent the model quotes, and plain code agrees that message is a clear yes (a "no", "not", "but", "instead", a question or a different action all stop the write, and the patient is asked again).
- A held time that ran out while the patient decided is taken again just before writing. If someone else has it by then, nothing is booked and other times are offered.
- One active appointment per patient, and the 24 hour cutoff, are enforced by the tools and the booking service.

If no model can be reached, the turn is rolled back and the patient gets one apology. The database is changed only through the tools, never by the model directly.

### Model configuration

Set these in the environment (`.env`); only the key is required:

| Variable | Purpose |
|---|---|
| `GEMINI_API_KEY` | API key for the model provider |
| `GEMINI_MODEL` | Gemini model (default `gemini-3.5-flash`) |
| `GROQ_API_KEY`, `GROQ_MODELS` | Groq key and models tried in order (default `qwen/qwen3.8-27b,openai/gpt-oss-120b,openai/gpt-oss-20b`); each must support tool calling |
| `LLM_PROVIDERS_CHAT`, `LLM_PROVIDERS_CALL`, `LLM_PROVIDERS_VOICE` | Which providers answer for web chat, phone calls and the browser voice assistant, in order (defaults `groq,gemini`, `groq,gemini`, `gemini,groq`). A provider with no key, or one that failed in the last minute, is skipped |
| `LLM_AGENT_MODEL` | Optional model for the agent (empty = `GEMINI_MODEL`); it must support function calling |
| `GEMINI_FALLBACK_MODEL` | Comma-separated backup Gemini models (default `gemini-3.8-flash`), tried in order when the primary fails or is out of quota |
| `LLM_AGENT_TIMEOUT_SECONDS`, `LLM_AGENT_MAX_TOKENS`, `LLM_AGENT_TEMPERATURE` | Per-call time limit (default 10 s), output limit, creativity |
| `LLM_AGENT_MAX_STEPS` | Most model calls in one turn (default 8) |
| `LLM_CONTEXT_MESSAGES` | How many recent messages the model sees (default 20) |
| `DIAGNOSTICS_API_KEY` | Enables `GET /internal/diagnostics/llm` (header `X-Diagnostics-Key`) |

Every message, including names and dates of birth, is sent to the model provider. Another provider can be added by implementing `LLMProvider` in `core/services/llm_service.py`.

### Protecting the public endpoints

The patient chat, the browser voice assistant and the call trigger are open to visitors, so they are limited. All of these are optional; the defaults are shown.

| Variable | Purpose |
|---|---|
| `OUTBOUND_CALL_ALLOWED_NUMBERS` | Numbers `POST /api/calls/trigger` may dial (comma separated) |
| `OUTBOUND_CALL_REQUIRE_ALLOWLIST` | When `true`, an empty list means no call can be placed. Default `true` in production (`APP_ENV=production`), `false` otherwise |
| `RATE_LIMIT_ENABLED` | `true`; set `false` only for load tests |
| `RATE_LIMIT_CHAT_PER_MINUTE` | Chat messages per visitor address per minute (30) |
| `RATE_LIMIT_VOICE_PER_MINUTE` | Voice session, turn and speech requests per visitor address per minute (30) |
| `RATE_LIMIT_CALL_TRIGGER_PER_HOUR` | Outbound calls started per visitor address per hour (5) |
| `CHAT_MAX_MESSAGE_CHARS`, `TTS_MAX_CHARS`, `VOICE_MAX_AUDIO_BYTES` | Longest chat message (2000), text to speak (1000) and voice recording (10 MB) |
| `CORS_ALLOWED_ORIGINS` | Other websites allowed to call the API (comma separated). The site and API share one address, so production needs none; development allows any origin when it is empty |

Limits are counted per backend process and per visitor address (read from `X-Forwarded-For` only when the request comes from your own proxy). Failed front desk logins are limited per address (5 in 5 minutes) and per account (20 in 15 minutes), so one visitor cannot lock the real front desk out. At start-up the backend logs a warning for each weak or missing setting (a short `AUTH_SECRET`, no Twilio token, no model key, and so on).

---

## 🗄️ Database Architecture

The data layer is organized around three core operational domains: **Clinic Scheduling**, **Patient & AI Conversations**, and **Bookings, Audits & Notifications**. All primary and foreign keys use **UUID (v4)** generated automatically via PostgreSQL's native `gen_random_uuid()` for distributed security and unpredictable identifiers.

### 1. Clinic & Scheduling
* **Locations**: Manages clinic branch details, physical addresses, and operational status (`UUID`).
* **Providers**: Represents doctors and clinicians associated with specific clinic locations (`UUID`).
* **Appointment Types**: Defines consultation categories (such as routine checkups or specialist visits) along with their default durations (`UUID`).
* **Slots**: Represents provider availability time blocks (`UUID`). Enforces `end_time > start_time`, strict uniqueness per provider and start time, slot lifecycle tracking (`status`: `available`, `reserved`, `booked`), and temporary active-call holds (`reserved_until`).

### 2. Patient Identity & AI Conversations
* **Patients**: Stores patient profiles, phone numbers, optional emails, origin (`source`: `assistant`, `front_desk`), and date of birth used for voice identity verification (`UUID`).
* **Conversations**: Tracks live AI phone calls and chat interactions, preserving dialogue states, message transcripts, collected patient details, and clinical identity verification timestamps (`identity_verified_at`) (`UUID`).

### 3. Bookings, Telephony, Audits & Alerts
* **Outbound Call Requests**: Manages jobs queued by the system to initiate automated outbound phone calls (`UUID`).
* **Outbound Calls**: Records individual telephony dialing attempts, provider Call SIDs, and call status lifecycle events (`UUID`).
* **Appointments**: Represents bookings linking the patient, slot, consultation type, and originating conversation (`UUID`).
* **Appointment Cancellations**: Dedicated audit log recording patient-initiated cancellations, reason, and the phone conversation in which it occurred (`UUID`).
* **Appointment Reschedules**: Dedicated audit log tracking patient-initiated reschedules, linking `old_appointment_id` to `new_appointment_id`, reason, and conversation (`UUID`).
* **Notifications**: Handles delivery of SMS and email confirmation receipts and reminders to patients (`UUID`).

---

### Core Enums

* **`ChannelType`**: `voice`, `outbound_call`, `chat`
* **`SlotStatus`**: `available`, `reserved`, `booked`
* **`PatientSource`**: `assistant`, `front_desk`
* **`AppointmentStatus`**: `booked`, `rescheduled`, `cancelled`, `completed`
* **`ConversationState`**: `started`, `identifying_patient`, `collecting_details`, `suggesting_slots`, `slot_reserved`, `reconfirming`, `booked`, `abandoned`, `failed`, `handed_to_front_desk`, `no_answer`, `busy`, `retry_scheduled`
* **`OutcomeType`**: `booked`, `abandoned`, `failed`, `handed_to_front_desk`, `not_reached`, `wrong_person`
* **`ConfirmationStatusType`**: `pending`, `sent`, `retrying`, `failed`, `flagged`
* **`OutboundCallRequestStatus`**: `waiting`, `processing`, `started`, `completed`, `cancelled`, `expired`, `failed`
* **`CallStatus`**: `dialing`, `no_answer`, `busy`, `answered`, `failed`
* **`NotificationChannel`**: `sms`, `email`
* **`NotificationStatus`**: `pending`, `sent`, `failed`

---

### Model Architecture Principles

* **Universal UUID Primary & Foreign Keys**: All tables use native `UUID(as_uuid=True)` with server-side `gen_random_uuid()` defaults for predictable security and collision prevention.
* **Directional Foreign Keys Only**: Relationships exist only where a foreign key column is defined (e.g. `Appointment` points to `Patient`, `Slot`, `AppointmentType`, and `Conversation`).
* **Zero Circular Imports**: Independent tables (like `Patient`, `Location`, `AppointmentType`) have zero imports of other models.
* **Database-Level Concurrency & Integrity Protection**:
  * **Double Booking Prevention with Slot Re-use**: Enforced via partial unique index `uq_active_appointment_slot` on `appointments.slot_id WHERE status = 'booked'`. Once an appointment is cancelled or rescheduled, its slot is freed immediately for other patients.
  * **Reschedule Self-Reference Guard**: Check constraint `old_appointment_id <> new_appointment_id` and unique `(old_appointment_id, new_appointment_id)` prevent cyclical self-rescheduling.
  * **Webhook Idempotency**: Enforced via `unique=True` on `outbound_calls.provider_call_id` and composite uniqueness on `(call_request_id, attempt_number)`.
  * **Open Request Deduplication**: Partial unique index on `outbound_call_requests.number_to_call WHERE status IN ('waiting', 'processing', 'started')` preventing duplicate outbound calls to the same patient while a call is active.
  * **Patient Identity Fast Lookups**: Composite index on `patients(full_name, date_of_birth)`.
  * **Referential Integrity**: All foreign keys enforce `ON DELETE RESTRICT` to guarantee no accidental deletion of medical or booking records.

---

## 🚀 Getting Started

### 1. Database & Environment Setup

#### Option A: Running PostgreSQL via Docker Compose (Recommended)
Start an isolated PostgreSQL 16 container with persistent storage:
```bash
docker compose up -d
```

#### Option B: Using a Local PostgreSQL Installation
Ensure your PostgreSQL instance is running on port 5432.

Configure your connection settings in `.env`:
```env
DATABASE_URL=postgresql+asyncpg://postgres:password@localhost:5432/iclinic
DB_ECHO=False
```

#### Optional settings

```env
# Front desk dashboard login (required to sign in at /frontdesk/login)
FRONTDESK_EMAIL=frontdesk@example.com
FRONTDESK_PASSWORD=choose-a-strong-password
AUTH_SECRET=long-random-string        # signs session tokens
AUTH_TOKEN_TTL_MINUTES=480

# Only these numbers may be dialled by POST /api/calls/trigger (comma-separated; empty = no limit)
OUTBOUND_CALL_ALLOWED_NUMBERS=+919876543210

# Confirmation SMS / email delivery attempts and the pause between them
NOTIFICATION_RETRY_ATTEMPTS=3
NOTIFICATION_RETRY_DELAY_SECONDS=1

# Tamil / Telugu voice: translation attempts per message
VOICE_ASSISTANT_TRANSLATION_ATTEMPTS=2
```

### 2. Install Dependencies

Install dependencies into your local virtual environment using `uv`:
```bash
uv sync
```

### 3. Run Database Migrations

Generate or apply migrations using Alembic:
```bash
# Generate a new migration revision
uv run alembic revision --autogenerate -m "initial_schema"

# Apply migrations
uv run alembic upgrade head
```

### 4. Seed Clinic Data (Optional)

Populate initial clinic branches, doctors, appointment types, fictional demo patients, and schedule slots
(today plus the next 21 days):
```bash
# Preview the data without modifying the database (dry-run)
uv run python -m src.data.seed --preview

# Insert new records and update existing patients/providers (Upsert)
uv run python -m src.data.seed

# Wipe old test seed data cleanly and re-populate from scratch
uv run python -m src.data.seed --reset

# Also add sample bookings, one reschedule, one cancellation and a few chats for the dashboard.
# They go through the real appointment service, and repeating the command adds nothing twice.
uv run python -m src.data.seed --demo
```

With Docker, run these inside the backend container, for example
`docker compose exec backend python -m src.data.seed --demo` (run `alembic upgrade head` first on a new database).
To start from an empty database again: `docker compose down -v`, `docker compose up -d`, then migrate and seed.

### 5. Run the Development Server

```bash
uv run uvicorn src.main:app --reload
```
### 6. Run the Tests

```bash
cd backend
uv run pytest                      # unit tests (no database changes)
```

The live end-to-end journey in `backend/tests/e2e` talks to a running backend and books, reschedules and cancels one
appointment for a test patient. It is skipped unless these are set (PowerShell shown):

```powershell
$env:E2E_BASE_URL="http://localhost:8000"
$env:E2E_PATIENT_NAME="Vikram Pillai"
$env:E2E_PATIENT_DOB="2 December 1969"      # a seeded patient with no active appointment
$env:E2E_PATIENT_PHONE="+919000000107"      # that patient's phone
$env:E2E_FRONTDESK_EMAIL="frontdesk@gmail.com"
$env:E2E_FRONTDESK_PASSWORD="frontdesk@123"
uv run pytest tests/e2e -q -s
```
