# StudyPilot

## Problem statement
Students often manage study tasks and schedules across disconnected tools. StudyPilot aims to provide a conversational productivity assistant through WhatsApp.

## Objectives
Build a maintainable, code-based student productivity agent and learn the software development workflow.

## Proposed features
Study planning, task management, reminders, and conversational assistance.

## Planned technology stack
FastAPI, Gemini, LangGraph, MongoDB, WhatsApp Cloud API, Trello, and a persistent scheduling mechanism.

## Current development status
Phase 2: optional asynchronous MongoDB connection and local student profile CRUD API. Student endpoints are for local development and must not be publicly exposed before authentication and authorization are implemented.

StudyPilot is an academic project exploring how an AI assistant can help students organize their productivity. WhatsApp platform eligibility and message template restrictions are deployment considerations; approval must not be assumed.

## Local development (Windows PowerShell)

From the project directory, create a virtual environment if `.venv` does not exist and activate it:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

Install the pinned dependencies:

```powershell
python -m pip install -r requirements.txt
```

Copy `.env.example` to `.env` if you want to customize the application metadata. Defaults work without a `.env` file or external API keys.

Start the development server:

```powershell
python -m uvicorn app.main:app --reload
```

The root endpoint is `http://127.0.0.1:8000/`, the health endpoint is `http://127.0.0.1:8000/health`, and interactive Swagger documentation is at `http://127.0.0.1:8000/docs` (OpenAPI JSON: `/openapi.json`). Stop the server with `Ctrl+C`.

Run the automated tests from the project directory:

```powershell
python -m pytest
```

## MongoDB configuration

The application uses PyMongo's asynchronous `AsyncMongoClient`. Copy `.env.example` to `.env` and set `MONGODB_URI` to your Atlas connection string and `MONGODB_DB_NAME` to a database name. Keep `.env` private; it is ignored by Git. Startup creates one pooled client, performs a ping and creates the unique student phone index. Shutdown closes the client. Without a configured or reachable database, `/` and `/health` remain usable while database-dependent routes return HTTP 503.

## WhatsApp Cloud API configuration (Phase 3A)

WhatsApp settings are optional; the backend continues to run without them. Copy the blank WhatsApp entries from `.env.example` into your private `.env` and fill them in only when you have credentials from your Meta app:

| Variable | Purpose |
| --- | --- |
| `WHATSAPP_ACCESS_TOKEN` | Credential used by future Cloud API requests. Stored as a secret value and masked in its representation. |
| `WHATSAPP_PHONE_NUMBER_ID` | Meta identifier for the WhatsApp phone number used by the app. |
| `WHATSAPP_BUSINESS_ACCOUNT_ID` | Meta WhatsApp Business Account identifier. |
| `WHATSAPP_VERIFY_TOKEN` | App-chosen token intended for future webhook verification. |
| `WHATSAPP_APP_SECRET` | Meta app secret intended for future webhook signature validation. Stored as a secret value and masked in its representation. |
| `WHATSAPP_API_VERSION` | Graph API version segment used by future requests, such as the version selected for your Meta app. |

Set all six values for `settings.whatsapp_configuration_ready()` to return `True`. This reports only that the settings are present; it does not contact Meta or verify that credentials, IDs, permissions, or the live connection work. Access token, verification token, and app secret values use Pydantic `SecretStr` and are not exposed through API routes or logged by this configuration helper. Keep `.env` private and use `.env.example` only as a placeholder template. No WhatsApp webhook or messaging endpoints are implemented in this phase.

## Student profile data

Each `students` document contains `name`, unique normalized `phone_number`, `department`, `semester` (supported range 1–12), `subjects`, IANA `timezone`, `preferences` (`study_start`, `study_end`, `language`), and UTC-aware `created_at` and `updated_at`. MongoDB stores an ObjectId in `_id`; API responses expose it as the string `id`. Phone numbers are not authentication identities.

## Student API

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/students` | Create a profile (201) |
| GET | `/api/students/{student_id}` | Retrieve one profile (200) |
| PATCH | `/api/students/{student_id}` | Partially update a profile (200) |
| DELETE | `/api/students/{student_id}` | Delete a profile (204) |

Malformed IDs return 400, missing profiles 404, duplicate phone numbers 409, invalid input 422, and unavailable database operations 503. There is no public phone lookup or list endpoint. These endpoints have no authentication or authorization and must remain local until access controls are added.

## Testing MongoDB behavior

The default `python -m pytest` suite uses isolated in-memory test doubles and does not require Atlas credentials or modify database data. Live persistence verification requires a configured `.env`; use only synthetic records in a dedicated test database. No live MongoDB integration test is enabled by default.

The connection pool belongs to the application lifespan: startup creates the client, checks readiness, and ensures the unique phone index; shutdown closes the client. `/health` checks whether the application process is responding. `/health/db` checks whether the configured database can respond to a ping.
