# Architecture

## Technology

StudyPilot uses Python 3.13, FastAPI, Pydantic 2 and Pydantic Settings, asynchronous PyMongo (`AsyncMongoClient`), MongoDB Atlas, HTTPX for Meta Cloud API calls, the official Google GenAI SDK behind a provider-neutral AI interface, and Pytest. Academic calculations and scheduling are deterministic application logic. MongoDB Atlas is the only database; no local database service is added.

## Processes and boundaries

```mermaid
flowchart LR
  Meta[Meta webhook] -->|HTTPS| Webhook[Webhook-only FastAPI :8001]
  Webhook -->|HMAC-authenticated, scoped events| Atlas[(MongoDB Atlas)]
  Incoming[Incoming worker] --> Atlas
  Scheduler[Scheduler worker] --> Atlas
  Outgoing[Outgoing worker] --> Atlas
  Outgoing -->|gated durable outbox| MetaAPI[Meta Graph API]
  Private[Private main API :8000] --> Atlas
  Private --> Students[Student CRUD]
  Incoming --> Agent[Internal agent / tools]
  Agent --> Academic[Academic services]
  Academic --> Atlas
  Agent -. external call only after policy gates .-> Gemini[Gemini API]
```

The webhook-only application exposes only `GET` and `POST /api/webhooks/whatsapp`. The main application also includes unauthenticated student CRUD and must remain on a private interface/network until authentication and authorization are added. Compose therefore publishes the webhook service only, and binds it to `127.0.0.1` unless an operator explicitly changes `WEBHOOK_BIND_ADDRESS` for an HTTPS ingress.

Workers are separate, explicitly launched processes. They use durable leases and retry records. They do not start from either web application. A database outage can cause worker iteration failures; sanitized logs report only operation and exception type. The services use bounded Mongo connection/server selection timeouts of 15 seconds.

## Message flow

```mermaid
sequenceDiagram
  participant M as Meta
  participant W as Webhook app
  participant D as MongoDB Atlas
  participant I as Incoming worker
  participant O as Outgoing worker
  M->>W: Raw request + X-Hub-Signature-256
  W->>W: HMAC check, JSON/schema and account scope
  W->>D: Atomic insert (unique receiving phone + message ID)
  W-->>M: Acknowledge only after insert/duplicate confirmation
  I->>D: Atomic claim with lease and claim token
  I->>I: Verify identity, route deterministic command/agent
  I->>D: Persist result or durable outgoing work
  O->>D: Claim eligible outgoing work
  O->>O: Recheck identity, consent/preference, allowlist, provenance and flags
  O->>M: Send only when every live gate allows
```

HMAC authenticates bytes to a holder of the configured app secret; it cannot prove that Meta originated the request if someone has that secret. Synthetic-source markers remain non-live-eligible after duplicate deliveries. Webhook acknowledgement and processing are separate: delivery acknowledgement confirms durable receipt, not completion of academic work.

## MongoDB collections

| Collection | Purpose and ownership |
| --- | --- |
| `students` | Student profile records; unique normalized phone index. Private API currently lacks authentication. |
| `academic_records` | Student-owned tasks and assignments, operation idempotency and status. |
| `exams` | Student-owned exam records and preparation metadata. |
| `study_plans` | Current plan, versioned history, sessions, source IDs and idempotency. |
| `student_reminders` | Reminder schedules and durable delivery state. |
| `student_reminder_preferences` | Per-student notification preferences / opt-out state. |
| `scheduler_jobs` | Durable scheduled dispatch jobs with claim lease and retry state. |
| `academic_summaries` | Student-owned daily/weekly summary snapshots and delivery provenance. |
| `student_memory_facts` | Bounded structured, sourced student memory with expiration. |
| `student_agent_memory` | Bounded per-student agent conversation and pending clarification state. |
| `student_recommendation_feedback` | Student-scoped recommendation feedback. |
| `whatsapp_incoming_messages` | Selected incoming message fields, synthetic provenance and processing state. |
| `whatsapp_incoming_processing_locks` | Scoped durable message-processing coordination. |
| `whatsapp_conversations` | Scoped conversation and registration/finalization state. |
| `whatsapp_student_identity_links` | Business-scoped identity linkage and verification/revocation state. |
| `whatsapp_outgoing_messages` | Durable outbound queue, provenance, consent and delivery state. |
| `whatsapp_delivery_status_events` | Provider delivery status history. |
| `whatsapp_recipient_preferences` | Messaging recipient opt-out and preference state. |

Collections are initialized through repository indexes on application/worker startup. MongoDB TTL indexes support some memory expiration only. TTL is asynchronous and is not a general retention/deletion policy. Academic records and WhatsApp message data need a separately approved retention, export and deletion process.

## Authorization boundary

Student IDs from models or user text are not trusted. Verified identity is resolved outside Gemini, and repository operations are scoped by the trusted student ID. Phone-number profile matching is not verified ownership. Tools validate strict schemas and cannot execute arbitrary Python, shell commands, database queries, or arbitrary functions. Mutations use explicit confirmation, operation IDs, ownership checks, stale-version checks and durable idempotency where implemented. External side effects do not have exactly-once guarantees.
