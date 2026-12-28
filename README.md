# StudyPilot

## Problem statement
Students often manage study tasks and schedules across disconnected tools. StudyPilot aims to provide a conversational productivity assistant through WhatsApp.

## Objectives
Build a maintainable, code-based student productivity agent and learn the software development workflow.

## Implemented capabilities
The repository includes student profile CRUD for private/local use, WhatsApp webhook intake and durable workers, verified identity linkage, an internal academic agent, academic records, deterministic study planning, reminders and summaries, student memory, progress analytics, and adaptive scheduling. Runtime processes and external integrations remain independently gated.

## Technology stack
Python 3.13, FastAPI, Pydantic Settings, asynchronous PyMongo, MongoDB Atlas, HTTPX, the Google GenAI SDK behind a provider-neutral interface, and Pytest. There is no LangGraph or Trello runtime dependency.

## Current development status
Phase 8B: feature-complete integration with security and deployment preparation. Offline tests and local smoke tests do not establish production readiness. Student endpoints remain unauthenticated and must stay private. WhatsApp live delivery and external Gemini use are disabled by default; provider eligibility, privacy review, consent and production operations still require separate verification.

StudyPilot is an academic project exploring how an assistant can help students organize their productivity. Provider eligibility and platform approval must not be assumed.

## Phase 8B documentation

- [Documentation index](docs/README.md)
- [Architecture and process boundaries](docs/ARCHITECTURE.md)
- [Academic tools, planning, adaptive formulas and metrics](docs/ACADEMIC_SYSTEM.md)
- [Security and provider privacy requirements](docs/SECURITY_PRIVACY.md)
- [Installation, configuration and runtime operations](docs/OPERATIONS.md)
- [Deployment preparation](docs/OPERATIONS.md#deployment-preparation)
- [Controlled demonstration checklist](docs/LIVE_DEMO_CHECKLIST.md)
- [Known limitations and roadmap](docs/LIMITATIONS.md)

The readiness script checks local configuration without sending messages or contacting Gemini. MongoDB connectivity is only checked when explicitly requested:

```powershell
python scripts/check_readiness.py --configuration-only
python scripts/check_readiness.py --check-mongodb
```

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

The main backend runs on port 8000 and includes the root, health, student, and WhatsApp webhook routes. To run only the webhook application on port 8001, use a second terminal:

```powershell
python -m uvicorn app.webhook_main:app --reload --port 8001
```

The webhook-only application exposes only `GET` and `POST /api/webhooks/whatsapp`, disables Swagger, ReDoc, and OpenAPI, and initializes MongoDB without registering student routes or creating the student index. Its local webhook URL is `http://127.0.0.1:8001/api/webhooks/whatsapp`.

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

Set all six values for `settings.whatsapp_configuration_ready()` to return `True`. This reports only that the settings are present; it does not contact Meta or verify that credentials, IDs, permissions, or the live connection work. Access token, verification token, and app secret values use Pydantic `SecretStr`. Keep `.env` private and use `.env.example` only as a placeholder template.

## WhatsApp webhook (Phase 3B)

Meta webhook verification uses `GET /api/webhooks/whatsapp` with `hub.mode=subscribe`, `hub.verify_token`, and `hub.challenge`. The route compares the supplied token with `WHATSAPP_VERIFY_TOKEN` using a constant-time comparison and returns the challenge as plain text only on success. Missing parameters return 400, a mismatch returns 403, and missing verification configuration returns 503.

Incoming events use `POST /api/webhooks/whatsapp`. The server reads at most 1 MiB of raw request bytes, computes HMAC-SHA256 using `WHATSAPP_APP_SECRET`, and compares it with the `X-Hub-Signature-256` header before parsing JSON. Missing or incorrect signatures return 401; malformed signed JSON returns 400; absent signature configuration returns 503; oversized bodies return 413. The parser supports multiple entries, changes, messages, and statuses. It extracts message identifiers, optional sender and business-scoped IDs, type, text for text messages, timestamp, receiving phone number ID, and business account ID. Delivery statuses remain separate and are not stored as incoming messages.

For local testing, run `python -m pytest tests/test_whatsapp_webhook.py tests/test_webhook_app.py`. The tests use synthetic secrets and payloads and make no Meta requests. To exercise verification manually against a local server, set a test-only `WHATSAPP_VERIFY_TOKEN` in `.env`, start the webhook-only application, then request `http://127.0.0.1:8001/api/webhooks/whatsapp?hub.mode=subscribe&hub.verify_token=YOUR_TEST_TOKEN&hub.challenge=local-check`. Do not use real credentials in shell history or screenshots. POST tests should calculate the signature over the exact bytes sent; the automated tests demonstrate this without external services.

The webhook-only app validates each production message against `WHATSAPP_BUSINESS_ACCOUNT_ID` and `WHATSAPP_PHONE_NUMBER_ID`. Scoped mismatches are rejected. Unscoped dashboard sample events are acknowledged and counted as synthetic, but are never stored as genuine messages. For production messages, the webhook returns success only after each message is inserted or identified as an existing record. Storage failures return HTTP 503 so Meta can retry. Keep the student CRUD endpoints local; webhook isolation does not add authentication or authorization to them. Do not expose the server through a public tunnel during this phase.

## Incoming message storage (Phase 3D.1)

Authenticated production messages are stored in MongoDB's `whatsapp_incoming_messages` collection through an asynchronous repository. Each record contains the WhatsApp message ID, optional sender phone number and business-scoped user ID, receiving phone number ID, message type, text only for text messages, original message time, UTC-aware received time, and a processing status initially set to `received`. The compound unique index on `(receiving_phone_number_id, whatsapp_message_id)` makes the atomic insert safe under concurrent deliveries. A duplicate insert is treated as already stored and never updates the existing document, so processing state is preserved on redelivery.

The webhook app uses the shared MongoDB lifecycle and initializes the message index without registering student routes or creating the student index. The normal backend also initializes both collections' indexes. If MongoDB is not configured or storage fails, incoming production message requests receive a retryable 503; this can lead to redelivery, which the unique index handles.

Only selected message fields are stored; the raw webhook body and delivery status payloads are not. Message text and sender identifiers are still personal data. Before production use, define a retention period, implement and verify scheduled deletion from the collection and applicable backups, restrict database access, and document the lawful purpose for retaining each field. This phase does not add a retention job or deletion API.

Run storage and webhook tests with synthetic data:

```powershell
python -m pytest tests/test_whatsapp_storage.py tests/test_whatsapp_webhook.py tests/test_webhook_app.py
```

The tests use an in-memory repository and do not modify Atlas or student records. For manual verification, configure the account ID, receiving phone number ID, app secret, and MongoDB URI in your private `.env`, start `python -m uvicorn app.webhook_main:app --port 8001`, then send a real test message to the configured WhatsApp number. Confirm the webhook response is successful and inspect only the synthetic test record in the dedicated database. Do not use real student data for this check. Dashboard sample events without account and phone scope are ignored as synthetic and will not create a record.

## Outgoing WhatsApp messaging service (Phase 3C)

`WhatsAppMessagingService` sends text or approved template messages through the Graph API endpoint constructed from `WHATSAPP_API_VERSION` and `WHATSAPP_PHONE_NUMBER_ID`. It uses `WHATSAPP_ACCESS_TOKEN` as a bearer header, a 10-second HTTPX timeout, and returns the first accepted message ID. `WHATSAPP_HTTPX_TRUST_ENV=false` explicitly disables environment proxy discovery by default; TLS verification remains enabled. Rejected responses retain only HTTP status and numeric Meta error code/subcode for sanitized worker diagnostics. It is a service only; there is no public send-message route and incoming webhook events are not connected to it.

Run mocked messaging tests with:

```powershell
python -m pytest tests/test_whatsapp_messaging.py
```

For a deliberate live test, ensure your private `.env` contains the access token, phone number ID, and API version. In Meta's WhatsApp Manager, use a template that is approved and available for your sender, and use an opted-in, verified test recipient in international digits-only form (country code included, no plus sign). Then run:

```powershell
python scripts/send_whatsapp_template.py --recipient 15551234567 --template approved_template_name --language en_US
```

Replace both example arguments with your approved template and test recipient. The script asks you to type `SEND` before making the live request. It prints only the accepted WhatsApp message ID. The recipient is never hardcoded in the script. Do not run this against an unverified or non-consenting recipient.

The service accepts plain text through `send_text`, but WhatsApp's customer service window limits when free-form messages may be sent. Under the current Business Messaging Policy, a business may reply without a template while the 24-hour customer service window is open; outside that window, only approved Message Templates may be sent. Recipients must opt in to subsequent messages. Check Meta's [WhatsApp Business Messaging Policy](https://whatsappbusiness.com/policy/) and current template status before sending. The endpoint's acceptance response does not mean a message was delivered; delivery status arrives separately by webhook.

Timeouts and network errors are surfaced as uncertain outcomes and are never automatically retried, since Meta may have accepted a request before the connection failed. Rate limits, token failures, invalid recipient errors, other API failures, and malformed success responses have distinct safe error types. The service does not log request bodies, credentials, or phone numbers. Durable event storage and duplicate-message protection must be implemented before using incoming events to trigger replies or registration actions.

For a one-record authorization diagnostic, `scripts/diagnose_whatsapp_help.py` requires a fresh (15-minute), authenticated, non-synthetic `HELP` source and its pending, never-attempted outbox reply. It requires a live-mode isolated test/dev database, exactly one recipient in the approved allowlist, disabled live gates before starting, `--confirm`, and the exact interactive phrase shown by the script. It uses `WhatsAppOutgoingMessageService` and atomically claims only that record; it does not inspect or resend failed/uncertain rows. The script enables delivery only in a temporary in-process settings copy, then restores the original disabled settings. It prints only sanitized Meta message/details, status, numeric code/subcode and trace ID. It does not modify `.env`.

```powershell
python scripts/diagnose_whatsapp_help.py --outgoing-message-id <fresh-outgoing-record-id> --confirm
```

Example payload shape (IDs and content are synthetic):

```json
{
  "object": "whatsapp_business_account",
  "entry": [{
    "id": "business-account-id",
    "changes": [{
      "field": "messages",
      "value": {
        "metadata": {"phone_number_id": "receiving-phone-id"},
        "contacts": [{"wa_id": "15550000001", "user_id": "scoped-user-id"}],
        "messages": [{
          "id": "wamid.synthetic-1",
          "from": "15550000001",
          "timestamp": "1700000000",
          "type": "text",
          "text": {"body": "Synthetic hello"}
        }],
        "statuses": [{"id": "wamid.outbound-1", "status": "delivered", "timestamp": "1700000001"}]
      }
    }]
  }]
}
```

## Student profile data

Each `students` document contains `name`, unique normalized `phone_number`, `department`, `semester` (supported range 1–12), `subjects`, IANA `timezone`, `preferences` (`study_start`, `study_end`, `language`, optional `daily_study_minutes`), and UTC-aware `created_at` and `updated_at`. MongoDB stores an ObjectId in `_id`; API responses expose it as the string `id`. Phone numbers are not authentication identities.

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

## Incoming message worker (Phase 3D.2)

The webhook stores authenticated production messages with `processing_status=received`. A standalone worker claims due records with MongoDB `find_one_and_update`, assigning a random claim token, worker ID, incremented attempt count, and UTC lease expiration. The compound unique message index remains unchanged. The worker is never started by either FastAPI application.

Run the worker separately from the project directory after configuring `MONGODB_URI` and `MONGODB_DB_NAME` in the private `.env`:

```powershell
python -m app.workers.whatsapp_worker
```

Worker behavior is configured with `WHATSAPP_WORKER_POLL_INTERVAL_SECONDS` (default `1.0`), `WHATSAPP_WORKER_LEASE_SECONDS` (default `60`), `WHATSAPP_WORKER_MAX_ATTEMPTS` (default `5`), `WHATSAPP_WORKER_RETRY_BASE_SECONDS` (default `2`), and `WHATSAPP_WORKER_RETRY_MAX_SECONDS` (default `300`). These values are also listed in `.env.example`. `Ctrl+C` or process termination requests graceful shutdown after the current processing attempt.

The lifecycle is `received → processing → completed`. The worker checks identity and then a placeholder processor accepts nonempty text messages. It sends no replies and changes no student profiles. Unsupported types and processor errors are stored only as sanitized error codes. Failures below the attempt limit return to `received` with capped exponential backoff; reaching the limit sets terminal `failed`. Expired leases are recovered: eligible records become due again, while exhausted records become failed. Completion and failure updates require the current claim token and an unexpired lease, preventing an expired worker from overwriting a newer claim.

Run worker tests with synthetic records and an in-memory Mongo-like test double:

```powershell
python -m pytest tests/test_whatsapp_worker.py tests/test_whatsapp_storage.py
```

This is at-least-once processing, not exactly-once processing. A worker can perform work and crash before recording completion. The current placeholder has no external side effects; any future external operation will need its own idempotency protection. Retries are bounded, and records that exhaust attempts remain available for inspection or future operator tooling. No automatic WhatsApp replies, registration, AI, voice handling, or reminders are implemented.

## Internal student identification (Phase 3D.3)

During worker processing, the sender phone number is normalized with the same shared `normalize_phone` function used when student records are created or updated. The student repository searches for up to two normalized matches so legacy ambiguity is detected even though the normal unique phone index should prevent duplicates. A phone match stores only the student ID and the outcome `existing_student_profile_match`; no name, department, or other profile data is copied into the message or returned to WhatsApp. A phone match is marked `unverified`: it does not prove control of the number or authorize disclosure of student information.

Other outcomes are `unknown_student`, `missing_sender_identity`, and `identity_conflict_or_ambiguity`. Webhook contact parsing associates a contact only when its `wa_id` matches that message's `from` value. It does not fall back to the first contact. Missing, mismatched, duplicate, or conflicting contact identities are not guessed; conflicts are carried into processing.

Business-scoped WhatsApp IDs are looked up only with the pair `(business_account_id, business_scoped_user_id)` in `whatsapp_student_identity_links`, protected by a compound unique index. Only records explicitly marked verified are considered a verified linkage. This phase has no endpoint or flow that creates verified links, and an unknown scoped ID is never automatically attached to a student. If a verified scoped link and phone match point to different profiles, the outcome is `identity_conflict_or_ambiguity` with no matched student ID.

The worker stores the identification outcome, matched student ID when appropriate, and linkage status in the same token-checked completion update. Completed records are not claimed again after restart. Records written before these identity fields existed remain readable through schema defaults; old `received` records without an attempt counter can still be claimed. The work is idempotent at message claim/completion, but it does not establish verified student ownership.

Run the identity and worker tests with:

```powershell
python -m pytest tests/test_student_identification.py tests/test_whatsapp_worker.py tests/test_whatsapp_storage.py
```

For a manual check, use a dedicated test database and a synthetic student profile with a test phone number, then start the webhook app and worker as described above and send a message from that number. Inspect only the message's identification status, matched student ID, and unverified linkage status. Do not use student data or expose the unauthenticated student CRUD API publicly. There is no manual verified-link operation in this phase; verified-link behavior is exercised with test doubles only.

## Persistent conversation state (Phase 3E.1)

Conversation state is stored separately in MongoDB's `whatsapp_conversations` collection. Each document has a conversation ID, business account and receiving phone IDs, optional sender phone and business-scoped user ID, a typed identity key, optional verified student link, current state, temporary registration data, UTC creation/update/expiration times, state version, and processed message IDs. Temporary registration data remains separate from permanent student profiles.

The state path is `new → awaiting_name → awaiting_department → awaiting_semester → awaiting_subjects → awaiting_study_preferences → awaiting_confirmation → completed`. Any active state may be cancelled. Completed, cancelled, and expired conversations are terminal. Reset returns an active conversation to `new` and clears its temporary data. These are state management primitives only; no registration questions or replies are connected.

An active conversation identity is scoped by business account and receiving phone number, plus a distinct identity kind and key. A business-scoped WhatsApp user ID is keyed together with its business account and is never treated as a phone number or global identifier. If there is no scoped user ID, the normalized international phone number is used under its own `phone_number` identity kind. A compound partial unique index prevents concurrent creation of multiple active conversations for the same scoped identity. Phone and scoped-user identities do not alias each other.

State changes use an expected `state_version` and an atomic conditional MongoDB update. The update also records the message ID in the conversation's processed-message set and as `last_processed_message_id`, so concurrent updates conflict and a duplicate message cannot advance state twice. Conversation retrieval marks due records `expired`; a later message may create a new conversation for that identity. Normal state changes refresh the inactivity expiration using `WHATSAPP_CONVERSATION_EXPIRATION_SECONDS` (default 86400 seconds).

An existing phone-number profile match is not verified ownership and never sets `linked_student_id`. A linked student ID can be placed on a conversation only when the internal identification result reports a verified business-scoped linkage. This phase has no public API and is not activated by the message worker.

Expiration changes state but does not delete conversation documents or temporary data. No TTL or scheduled deletion is enabled. Decide a retention period and implement deletion for expired conversations and any backups before production use. Conversation identity fields and temporary registration data require restricted database access.

Run the synthetic conversation tests with:

```powershell
python -m pytest tests/test_whatsapp_conversations.py
```

For a manual repository check, use a dedicated test database and a temporary local Python script that constructs a `StoredWhatsAppIncomingMessage` with synthetic business, receiving-phone, and sender identifiers, calls `ConversationStateService.get_or_create_for_message`, then calls `advance` with a new synthetic message ID. Inspect the resulting document in `whatsapp_conversations` and verify that `state_version` increments and `expires_at` is UTC-aware. The conversation service is not exposed through HTTP, and the existing worker does not invoke it yet.

## Internal conversational registration engine (Phase 3E.2)

`StudentRegistrationService` is a deterministic internal engine. It is not registered as an API route and the incoming-message worker does not call it. It returns structured results, including suggested reply text, to a future orchestration phase; it does not send replies. There is no LLM involved.

The interaction requires the sender to type `REGISTER` before any registration information is collected. The engine then validates name, department, semester (1–12), a comma-separated subject list, study start and end times, preferred language, and an IANA timezone. `DEFAULT` selects the documented values of 08:00, 20:00, `en`, and `Asia/Kolkata`; the final summary lists each default used. Invalid input leaves the current state and stored answers unchanged. `HELP` explains the process; `RESTART` clears temporary answers; `CANCEL` ends the active conversation and clears them. Commands are case-insensitive.

Answers remain in the conversation's temporary registration data in `whatsapp_conversations`. A profile is built with the existing `StudentCreate` validation and written only after the sender explicitly replies `CONFIRM` to the complete summary. Temporary data is cleared when the conversation completes. Registration requires a valid sender phone number from the incoming message because a business-scoped user ID is not a phone number. A phone-number profile match is not proof of ownership: the engine blocks registration for a matching profile and does not disclose its details. Missing, conflicting, or ambiguous identity inputs are also blocked.

Confirmation is protected by an atomic conversation finalization marker and a stable registration operation ID with a unique student index. If the profile insert succeeds but the process loses the result before updating the conversation, a repeated confirmation finds the operation marker and completes the conversation without inserting a second profile. Duplicate message IDs cannot advance state again. These protections reduce duplicate writes; they do not create a distributed transaction across MongoDB collections.

This phase deliberately does not activate registration from the webhook worker, publish reply text, create a public registration endpoint, or provide an account ownership verification flow. Existing unauthenticated student CRUD routes remain unsuitable for public exposure. Conversation data contains personal information and must be covered by access controls, a defined retention period, and deletion procedures for primary data and backups. Expiration marks conversations inactive but does not delete their documents.

Run registration and conversation tests with:

```powershell
python -m pytest tests/test_student_registration.py tests/test_whatsapp_conversations.py
```

The tests use synthetic Mongo-like collections and synthetic identities; they do not connect to MongoDB or Meta. For a manual local check, use the same pattern with a dedicated non-production database: construct the internal registration service, supply synthetic `StoredWhatsAppIncomingMessage` objects and an `unknown_student` identification result, then submit `REGISTER`, each requested answer, and finally `CONFIRM`. Inspect the conversation state and student count between steps. Do not run this against real student data or connect it to automated replies in this phase.

## Deterministic study planning and rescheduling (Phases 5C/5D)

Study planning runs inside the verified academic tool boundary. The planner reads only authorized student context and the owner-scoped `academic_records` and `exams` data already loaded there. It does not send this context to Gemini. Gemini classifies the request and extracts supplied values; the deterministic service computes every score, slot, break, split, and unscheduled-work result. There is no public planning API, and neither the main nor webhook application enables live WhatsApp AI processing.

Generation first creates a preview. The agent returns the validated schedule, estimated durations, and unscheduled work, then requests the existing student-bound confirmation. Confirmation persists that exact preview; it does not recalculate a different schedule. `study_plans` stores one current plan per student, period, and start date, with plan and state versions, generation time, timezone, source academic IDs, source digest, sessions, and prior plan snapshots. Unique owner/period/start-date indexing and atomic expected-version updates prevent competing saves from silently overwriting each other. Session mutation operations have durable operation IDs.

The score is `0.25 × deadline proximity + 0.20 × academic importance + 0.15 × overdue + 0.20 × exam urgency + 0.10 × remaining workload + 0.10 × explicit priority`. Every component is in `[0,100]`. Deadline proximity is 100 for due today/overdue, 85 within two days, 65 within a week, 40 within two weeks, 20 later, and 0 with no deadline. Overdue is 100 only when the date is before the student's local date. Base academic importance is 50 for tasks, 75 for assignments, 90 for exams. Exam urgency is 100 within two days, 75 within a week, 45 within two weeks, 15 otherwise, and 0 for non-exams. Remaining workload is `min(100, estimated minutes / 120 × 100)`. Explicit priority is low=25, medium=60, high=100. Default record priority supplies that component unless a validated user override is supplied. Ties sort by score descending, deadline ascending (missing dates last), record type, title case-folded, then source ID.

`available_minutes` is a per-day study cap; weekly plans apply it independently to each of seven days. Sessions are split into at most 50 study minutes by default, with 10-minute gaps (break time does not consume the study-minute cap). Student `study_start` and `study_end` preferences bound daily slots. Today's first session cannot start in the past. Times are generated in the student's IANA timezone and stored as UTC-aware timestamps. Date-only academic deadlines remain dates and are never assigned invented times. Records without an explicit estimate appear under unscheduled work as `missing_duration_estimate`; their duration is never guessed. Remaining estimated work that cannot fit is reported as unscheduled. Completed/deleted academic records are excluded, and completed sessions are carried into a replacement plan; skipped work remains eligible for reallocation. Planned time and actual completed time are separate, and completion is always explicit.

If profile preferences do not include `daily_study_minutes`, a request must state available minutes. Subjects must come from authorized student context. Session state transitions use a plan version and state version; stale writes fail. The system provides at-least-once-safe idempotency for repository mutations but makes no exactly-once claim across external effects. Historical plan snapshots are embedded in a MongoDB document, so retention/compaction policy is needed before very long-lived use. Prioritization weights and block/break sizes are service defaults in `app/services/study_planning_service.py` and can be configured by constructing the service with another normalized weight set.

Run the offline planner smoke and tests with the project's virtual environment:

```powershell
.\.venv\Scripts\python.exe scripts\test_study_planning.py
.\.venv\Scripts\python.exe -m pytest tests\test_study_planning.py
.\.venv\Scripts\python.exe scripts\test_academic_management.py
.\.venv\Scripts\python.exe scripts\test_ai_agent.py
```

An optional MongoDB check requires an isolated database name such as `studypilot_test_local_001`, a configured `MONGODB_URI`, and a distinct `MONGODB_DB_NAME`. It refuses a live runtime and requires the exact confirmation phrase. It writes and then deletes only a plan under a newly generated synthetic ObjectId:

```powershell
.\.venv\Scripts\python.exe scripts\test_study_planning.py --mongo-test-db studypilot_test_local_001
```

Add `--debug` to that command to print sanitized pass/fail stages for database connection, index creation, synthetic context setup, planning, persistence, retrieval, and cleanup. Failure diagnostics include an exception category and safe error code/detail; they never print the MongoDB URI or credentials.

The smoke test uses 15-second connection and server-selection timeouts, keeps the driver's normal TLS verification, and emits only a short sanitized failure. No live MongoDB test is run by the default suite. The planner is not wired to the WhatsApp worker; proactive reminders, adaptive learning, long-term memory, and Phases 6/7 tools remain unavailable.

## Verified WhatsApp identity linkage (Phase 3E.3)

Student identification and identity verification are separate. A normalized phone match can report `existing_student_profile_match` with `linkage_status=unverified`; it does not prove ownership. Only an active, operator-approved linkage in `whatsapp_student_identity_links` can produce a verified identification result. Revoked or past-due phone linkages never grant verified status.

Each linkage records a linkage ID, student ID, business account ID, receiving phone number ID, identity kind and key, optional scoped WhatsApp user ID and normalized sender phone, verification status and method, a non-sensitive verification reference, UTC lifecycle timestamps, revalidation time, and active status. A compound unique active index scopes identity by `(business_account_id, receiving_phone_number_id, identity_kind, identity_key)`. Phone and business-scoped IDs use different kinds. Old records without the complete receiver and identity-kind scope are not trusted. Startup replaces the prior under-scoped unique index with the scoped index.

The local operator workflow is:

```powershell
python -m scripts.verify_whatsapp_identity
```

The script requires the configured `MONGODB_URI`, `WHATSAPP_BUSINESS_ACCOUNT_ID`, and `WHATSAPP_PHONE_NUMBER_ID`. For linking, enter the receiving phone ID, a stored message ID, the selected student ID, and a non-sensitive internal case reference. The tool loads that message from the authenticated webhook storage, validates its account scope and sender identity, checks that its normalized phone agrees with the selected student profile when a phone is available, and displays a summary without private profile fields. The operator must independently establish profile ownership through a trusted process and type `APPROVE`. Matching phone numbers, profile details, WhatsApp possession, and completing registration are not proof. The tool does not store the independent evidence itself. Use only a case or ticket reference; never enter identity documents, passwords, or personal evidence.

Revocation is a separate action. The operator enters a linkage ID, reviews its minimal scope summary, and types `REVOKE`. Revocation atomically changes the status and deactivates the link; repeated revocation is safe. A new approval cannot overwrite an active conflicting link. Phone-only links are automatically due for revalidation after 180 days. Business-scoped ID links do not have a time expiration in this phase; revoke them when the trusted operator process or account relationship requires it.

Identification chooses one identity kind for verification. If a business-scoped ID is present, lookup uses that ID with the business and receiving-phone scope; it does not fall back to a verified phone linkage. A phone profile match may still be reported as unverified. If a verified linkage and a phone profile match identify different students, identification returns an ambiguity result with no student access. Conversation identity kinds remain separate. An active unverified conversation can be atomically upgraded for the same scoped identity after fresh verification; a revoked or stale cached linkage causes a conflict and does not authorize access.

Manual local testing should use a dedicated non-production database and synthetic profiles/messages. Run the interactive script only when an authorized operator is available to make the independent ownership decision. Automated tests use test doubles and make no MongoDB Atlas or Meta calls:

```powershell
python -m pytest tests/test_whatsapp_identity_verification.py tests/test_student_identification.py tests/test_whatsapp_conversations.py
```

## Automatic WhatsApp replies and durable outgoing delivery (Phase 3E.4)

Incoming production messages are authenticated and stored by the webhook application. Only that signed, scope-validated storage path marks a record as an authenticated source; locally injected test records without that marker become synthetic and cannot establish live-send eligibility. The incoming worker serializes routed messages for a business-account/receiving-number/identity scope, identifies the sender, applies the internal registration state machine when appropriate, and creates at most one `whatsapp_outgoing_messages` outbox record per scoped incoming message. Conversation results are persisted with their message ID so a worker restart or duplicate webhook can recover the same reply without advancing registration twice. Opt-out commands update `whatsapp_recipient_preferences`; STOP suppresses later replies until START/UNSTOP.

The outgoing worker is separate from both FastAPI applications and runs with:

```powershell
python -m app.workers.whatsapp_worker
python -m app.workers.whatsapp_outgoing_worker
```

The outgoing worker atomically claims due outbox rows, checks account and receiving-number scope, recipient allowlist, opt-out state, verified identity when required, and the 24-hour customer-service window measured from the trusted incoming Meta timestamp. It then uses the existing HTTPX messaging service. A successful Meta response stores the message ID. Rate-limit rejections receive bounded backoff. Network timeout, an invalid success response, or an expired dispatch lease is marked `delivery_uncertain` and is never automatically retried, because Meta may already have accepted the request. The uniqueness key is business account + receiving number + source incoming message ID.

Delivery statuses are signature-authenticated and stored in `whatsapp_delivery_status_events`, including events that arrive before the outgoing API response is recorded. Once a Meta message ID is correlated, status updates use their event timestamp and progression rank; older `sent` events cannot replace a newer `delivered` or `read` status. Unknown message IDs remain pending for later correlation.

All sending controls are safe by default: `WHATSAPP_RUNTIME_ENVIRONMENT=test`, `WHATSAPP_AUTOMATIC_REPLIES_ENABLED=false`, `WHATSAPP_LIVE_OUTGOING_DELIVERY_ENABLED=false`, `WHATSAPP_OUTGOING_TEST_MODE=true`, `WHATSAPP_LIVE_DELIVERY_OPERATOR_CONFIRMED=false`, and `WHATSAPP_OUTGOING_RECIPIENT_ALLOWLIST` is empty. A live configuration is rejected unless runtime mode is explicitly `live`, test mode is off, both reply and live-delivery flags are on, the operator-confirmation flag is true, a nonempty `MONGODB_URI` is provided, `MONGODB_DB_NAME` exactly matches `WHATSAPP_LIVE_DATABASE_NAME`, WhatsApp account/API credentials are present, and the explicit recipient allowlist contains valid international numbers. Messages outside the 24-hour window are suppressed; this phase does not send templates for them. Keep outgoing sending disabled until the recipient, account, support, consent, and retention settings have been reviewed. No public send endpoint exists.

Keep separate test and live credentials, environment files, and MongoDB databases. Configure test webhooks with test app secrets and use a test database. Configure a live environment only with its separately issued Meta credentials and explicitly named live database. Do not reuse a live Meta app secret or access token in local test environments, and do not point a test webhook or worker at the live database. The application rejects mixed test/live flags and a live database-name mismatch; operators must still ensure the URI credentials actually target the named environment.

Messages received while `WHATSAPP_OUTGOING_TEST_MODE=true` are persisted with `synthetic_source=true` at ingestion. The outbox copies that immutable provenance, and duplicate webhook deliveries never update the existing incoming record or outgoing reply. Dispatch rejects synthetic outbox records and also loads the source incoming record again, requiring its authenticated marker, non-synthetic flag, matching account/receiver/normalized sender, and exact original timestamp. Changing configuration later cannot make an already stored synthetic record eligible. The allowlist is recipient-level operator authorization; `WHATSAPP_LIVE_DELIVERY_OPERATOR_CONFIRMED=true` is a separate explicit operator decision to enable live dispatch.

HMAC-SHA256 proves that a request was signed with the configured app secret and was not altered after signing. Anyone possessing the real signing secret can create a locally signed request, so HMAC alone cannot distinguish Meta delivery from a locally constructed request. Test mode marks those incoming records synthetic, but a locally constructed valid signature received while the live environment is enabled is indistinguishable from Meta at the webhook. Protect live signing secrets, isolate test credentials/databases, and never run local synthetic webhook scripts with live credentials.

Automatic replies cover a small generic welcome/help response, registration prompts already defined by the internal registration service, and opt-out controls. A profile phone match remains unverified and receives no private profile information. Verified-profile responses recheck the identity linkage at dispatch. No AI or study-management behavior is included. The workers use at-least-once processing; the durable outbox prevents duplicate work creation, but no exactly-once guarantee is claimed for external delivery. `delivery_uncertain` records require safe operator reconciliation before any manual resend. Delivery-status and opt-out records need defined retention and deletion procedures.

Run the full synthetic test suite without live Meta requests:

```powershell
python -m pytest -q
```

For local manual testing, use a dedicated non-production MongoDB database and synthetic identity/message data. Leave live delivery disabled and inject mocked HTTPX transports in tests. Do not use a public student CRUD API, real recipients, real access tokens in scripts, or the real `.env` file for test changes. A direct live-send test is intentionally not part of Phase 3E.4.

This remains an internal local tool, not a public endpoint. There is no OTP delivery or external authentication provider. Operator workstation access, MongoDB credentials, and the independent verification process are trusted security boundaries. The system records only a reference and cannot validate that the operator's external evidence was adequate. Revalidation is enforced during lookup but does not automatically notify operators. Identity records and references need a defined retention and audit policy. Verified identification still does not expose profile details in WhatsApp responses.

## Provider-independent AI and academic intent recognition (Phases 4A/4B)

`app/ai/provider.py` defines asynchronous text and Pydantic-structured generation contracts with optional token usage metadata. `GeminiAIProvider` is the initial adapter and is created only when a caller requests classification; importing the app or starting FastAPI does not create a client or make a request. The provider keeps the model in configuration and uses Google’s official `google-genai` SDK. The selected default is `gemini-3.5-flash-lite`, listed in Google’s [Gemini API model catalog](https://ai.google.dev/gemini-api/docs/models); the user’s Gemini account/model entitlement cannot be confirmed until an explicitly confirmed synthetic live smoke call succeeds. The SDK supports async `client.aio.models.generate_content` and Pydantic response schemas in its [Python documentation](https://googleapis.github.io/python-genai/).

AI is off by default: `AI_ENABLED=false`, `AI_PROVIDER=gemini`, `AI_TEST_MODE=true`, `GEMINI_API_KEY=` (stored as `SecretStr`), `GEMINI_MODEL=gemini-3.5-flash-lite`, `AI_REQUEST_TIMEOUT_SECONDS=20`, `AI_MAX_RETRIES=1`, and `AI_MAX_OUTPUT_TOKENS=512`. Invalid limits are rejected by Pydantic. Test mode prevents an uninjected Gemini provider from making network requests. The app has no AI startup hook and no AI call in either WhatsApp worker or router.

`AcademicIntentClassifier` handles exact `REGISTER`, `CONFIRM`, `CANCEL`, `RESTART`, `HELP`, `STOP`, and `START` commands deterministically before AI. If called with `active_registration=True`, it returns control to the registration service without sending the answer to a provider. Greetings and basic help work locally while AI is disabled. Other requests receive a safe unavailable fallback when AI is disabled or the provider fails.

For other synthetic text, the classifier sends a constrained academic-only prompt to the configured provider and validates the response as `AcademicIntentResult` and typed `AcademicEntities`. With external AI enabled, callers must explicitly pass `synthetic_input=True`; otherwise the classifier returns a safe offline fallback without creating a Gemini provider. The result can describe task, assignment, exam, reminder, study-plan, progress, and preference intents, which the internal provider-independent tool registry maps only to allowlisted contracts. Future-feature intents only report classification; they do not claim an action occurred. Intent recognition is separate from execution readiness: a known action remains its intent, while `action_ready`, missing_required_information, context_required_information, and clarification_needed describe what is needed before execution. User-provided gaps can trigger a question; study-plan subjects are deferred to authorized student context and are never invented or requested solely because they are absent. Explicit academic abbreviations (AI, ML, CV, NLP) are preserved without context and expanded only when supplied authorized context matches uniquely. Assignment due dates and exam dates may be date-only; exact reminder times remain required, and an unstated exam time stays unknown. Relative `today`, `tomorrow`, and `next <weekday>` dates are resolved with an injectable aware reference time and the student's IANA timezone. Other ambiguous dates are left to clarification. Optional confidence is an uncalibrated model hint, not a probability.

Model text is untrusted. Structured output is revalidated in Python, the model has no tools, and arbitrary code or MongoDB queries are not accepted by the schema. Provider errors are translated into sanitized internal error codes; credentials, raw provider errors, and message text are not logged. Do not submit real WhatsApp content, student information, phone numbers, identity details, or credentials. Classification remains disconnected from live message processing while provider data-handling requirements are unresolved.

The offline smoke test reports intent accuracy separately from readiness, including whether user clarification or authorized context is still needed. It uses only a local mock provider and synthetic prompts:

```powershell
python scripts/test_ai_intents.py
```

For a live synthetic-only check, use a disposable shell and a Gemini key intended for development. Set `AI_ENABLED=true`, `AI_TEST_MODE=false`, and `GEMINI_API_KEY` in the process environment, then run:

```powershell
python scripts/test_ai_intents.py --live
```

The script requires typing `SEND SYNTHETIC PROMPTS TO GEMINI` before its eight synthetic examples are sent. It does not connect to MongoDB or WhatsApp. The account/model availability check is not performed by automated tests, which use mocked providers only.

## Internal academic tool registry and agent orchestration (Phases 4C/4D)

`app/ai/tool_registry.py` contains provider-neutral tool definitions, strict Pydantic argument/output contracts, an intent-to-tool allowlist, and a controlled dispatcher. The dispatcher rejects unknown tools and extra or invalid arguments, requires an internally verified student identity for every tool, applies bounded execution timeouts, sanitizes failures, and requires a one-time confirmation grant for state-changing calls. A grant is bound to the verified student, tool name, validated argument digest, and expiry. The model cannot supply a student ID or trusted record ID as a tool argument; context references must resolve against records from the verified student's context, and ambiguous matches are clarified.

The default registry defines contracts for tasks, assignments, exams, study plans, reminders, progress, and preferences. Phase 5A/5B now provides student-scoped task, assignment, and exam handlers; study plans, reminders, progress, and preferences remain `feature_unavailable`. Tests and the offline smoke script can still register explicitly labelled mock handlers. A success response is emitted only when a registered handler returns a valid typed output with `status="success"`.

`AgentOrchestrator` is an internal service and is not registered in either FastAPI application or the WhatsApp worker. It handles deterministic commands before classification, checks the caller-provided verified identity before loading context, and loads student data only through an injected context provider whose returned student ID must match the verified identity. Profile subjects, preferences, and other student context stay out of Gemini prompts; the orchestrator resolves abbreviations and relative dates locally. The `synthetic_input` flag is a trusted internal caller assertion. The live test script sends only fixed synthetic prompts and uses synthetic student context.

Conversation memory is bounded and in-process. It keeps short outcome summaries, pending clarification fields, and expiring confirmation arguments; it does not retain user message text. Per-identity calls are serialized in-process so a confirmation cannot run twice concurrently in one process. Memory and confirmation state are not durable or shared across workers, so this checkpoint must not be connected to live WhatsApp processing. Production activation needs durable conversation/confirmation state and the real academic business logic.

Run the offline agent smoke test (no provider, database, or WhatsApp calls):

```powershell
python scripts/test_ai_agent.py
```

For an explicitly confirmed synthetic Gemini test, configure `AI_ENABLED=true`, `AI_TEST_MODE=false`, and `GEMINI_API_KEY` in the process environment, then run:

```powershell
python scripts/test_ai_agent.py --live
```

The script requires typing `SEND SYNTHETIC AGENT PROMPTS`. It uses fixed synthetic text and synthetic identity/context fixtures; academic tools stay unavailable in live mode, so the script cannot mutate student data or send WhatsApp messages. `AI_ENABLED` remains false by default in `.env.example`; no additional environment variables are required for this checkpoint.

## Academic tasks, assignments, and exams (Phases 5A/5B)

Tasks and assignments share the `academic_records` MongoDB collection and use `record_type` (`task` or `assignment`) to keep their common title, subject, deadline, priority, status, and timestamps in one schema. Exams use the separate `exams` collection for exam date/time, preparation status, syllabus topics, and preparation duration. Both collections store the trusted BSON student ObjectId and are queried with that owner in every operation. Compound indexes support owner/type/status/deadline/subject lookups; unique owner/operation indexes protect create retries. Date-only due dates and exam dates are stored as ISO calendar dates. Optional time fields stay empty unless supplied. Created/updated/completed timestamps are UTC-aware; overdue and days-remaining calculations use the student's IANA timezone.

The internal service layer validates subjects against the authenticated student's profile. Tool handlers receive the student ID only from the verified dispatcher context, never from Gemini. Tasks, assignments, and exam changes require the existing explicit confirmation flow. Create retries use a persisted owner-scoped operation ID and payload hash; updates atomically record applied operation IDs; completion is an atomic status transition; deletion is a soft delete with an operation tombstone, so retrying the same confirmed operation does not repeat a destructive change. Ambiguous names or subjects are clarified rather than resolved by guessing. The agent is still disconnected from both WhatsApp workers and no academic HTTP routes were added.

Use the synthetic offline smoke test to exercise the tool-to-service path without MongoDB, Gemini, WhatsApp, or student data:

```powershell
python scripts/test_academic_management.py
```

Automated coverage uses synthetic repositories and mocked classifiers:

```powershell
python -m pytest tests/test_academic_management.py tests/test_ai_agent.py -q
```

An optional MongoDB smoke run requires an explicitly named database containing `test`, `dev`, or `sandbox` that differs from `MONGODB_DB_NAME`. It inserts one randomly identified synthetic student, tests task/assignment/exam persistence and retry idempotency, then removes only that synthetic student's records. The exact database name must be confirmed interactively:

```powershell
python scripts/test_academic_management.py --mongo-test-db studypilot_phase5_test
```

The script requires `MONGODB_URI` and exact confirmation `USE NON-PRODUCTION DATABASE studypilot_phase5_test`. Do not select a live database. Existing academic collections and indexes are not dropped or migrated. Soft-deleted records are retained as idempotency tombstones; a retention and purge policy is still needed. Agent pending clarification/confirmation state is persisted in the owner-scoped `student_agent_memory` collection. The tools are not connected to live WhatsApp processing, and no live Gemini request is used by these tests.

## Durable scheduler and reminders (Phases 6A/6B)

The scheduler is a separate process (`python -m app.workers.scheduler_worker`) and is not started by either FastAPI application or the incoming/outgoing WhatsApp workers. It reconciles open academic records and pending study sessions into owner-scoped reminders in `student_reminders`, and durable due work in `scheduler_jobs`. Unique owner/event and job-key indexes, atomic `find_one_and_update` claims, claim tokens, leases, bounded attempts, and capped exponential backoff make retries safe across concurrent workers and restarts. Reconciliation pages through students over successive polls so a large student collection does not permanently starve after its first batch.

Default timing is one day before an assignment/task, three days and one day before an unready exam, and 15 minutes before a pending study session. Date-only deadlines keep the time unknown and use the configured local notification time (`09:00` by default); times are converted through the student's IANA timezone and stored UTC-aware. Notification times are shifted into the preferred-hours window and outside quiet hours. For explicit custom reminders, the internal agent tool requires the existing confirmation flow and an aware future timestamp. Preferences are opt-in by default. The internal tools currently expose setting and viewing reminders; service operations also support update and cancellation. Reminder content is deterministic and contains only a short event title.

Scheduled notifications enter the durable WhatsApp outbox as a distinct `scheduled_notification` source with no fabricated incoming-message ID. The scheduler rechecks the source record, consent, current verified identity, recipient opt-out, and notification window. The outgoing worker rechecks current source state and identity again immediately before dispatch. Outside WhatsApp's customer-service window, only a configured approved template can be queued; if `REMINDER_TEMPLATE_NAME` is empty the reminder is suppressed and no API request is made. Delivery still requires the separate pre-existing explicit live database, recipient allowlist, operator confirmation, and live-delivery gates. Phase 6 tests do not send real messages.

Scheduler settings in `.env.example` control poll interval, page/batch size, lease, maximum attempts, and retry bounds. Reminder settings control lead times, local time for date-only events, catch-up window, and optional approved template name/language. Run the scheduler in its own process only after configuring MongoDB:

```powershell
python -m app.workers.scheduler_worker
```

Run the offline synthetic reminder smoke test, or opt into a dedicated isolated MongoDB database (name must contain `test`, `sandbox`, or `dev`, differ from `MONGODB_DB_NAME`, and be confirmed exactly):

```powershell
python scripts/test_reminders.py
python scripts/test_reminders.py --mongo-test-db studypilot_phase6_test --debug
python -m pytest -q
```

The MongoDB smoke uses 15-second connection/server-selection timeouts and removes only its randomly keyed synthetic reminder and scheduler job. No collection or index is dropped. Scheduled delivery is at-least-once across the database/outbox boundary; the outbox unique source key prevents duplicate queue rows, while uncertain Meta acceptance remains non-retryable. This is not an exactly-once guarantee. Retention/deletion policy for reminder and scheduler history, preference-management user conversation UX, approved template deployment, and monitoring/alerting remain operational work. No new public reminder API was added and the agent remains disconnected from live WhatsApp processing.

### Daily briefings and weekly academic summaries (Phases 6C/6D)

The same scheduler now creates distinct `daily_briefing` and `weekly_summary` jobs in `scheduler_jobs`. A per-student preference document in the existing `student_reminder_preferences` collection controls explicit daily and weekly opt-ins, local delivery times, weekly weekday (Monday is `0` through Sunday `6`), and timezone. Both are disabled by default. Existing preferred-hours and quiet-hours settings shift scheduled delivery times; account-level WhatsApp opt-out still suppresses delivery. Jobs use a unique student/type/report-period key. Generated content is audited in `academic_summaries`, with a unique student/type/period index; the same snapshot and outbox source key are reused on retry. Missed jobs expire after `ACADEMIC_SUMMARY_CATCHUP_WINDOW_MINUTES` (default 120).

A daily briefing reports active tasks/assignments due today, open overdue work, deadlines in the following seven days, exams in the following seven days, today's saved sessions, and deterministic priorities from the Phase 5 planner. If no saved daily plan exists and the student has a configured daily study duration and subjects, it includes a proposed schedule marked as not saved. It never saves or replaces a plan during reporting. Missing availability produces the rest of the briefing without a proposed schedule.

Weekly reports cover the preceding Monday through Sunday in the student's timezone, converted to UTC boundaries for timestamp comparisons. Task and assignment completion counts use each record's `completed_at` within that period. Planned study minutes sum the planned durations for sessions scheduled during that week. Actual logged minutes sum only explicit `actual_completed_minutes` for sessions with an explicit `completed_at` in that week. Older completed sessions with no completion timestamp or no logged duration are identified as incomplete data and are not assigned an invented time. Subject totals separate scheduled planned time from completed logged time. Completion rate is **records due during the week that were completed by the end of that week ÷ all task and assignment records due during the week**. It is “not enough data” when the denominator is zero or legacy completed records lack the timestamp needed to determine whether they count. Pending and overdue counts describe current open work at report generation. Upcoming deadlines/exams cover the next seven local days.

Scheduled summaries are stored before queueing, use an outbox source distinct from incoming messages, and are revalidated against current academic records immediately before sending. The persisted lifecycle distinguishes generated, queued, suppressed, accepted, delivered, failed, and expired summaries; “accepted” means Meta accepted the request, not that the recipient received it. Delivery still requires the existing live database, recipient allowlist, operator confirmation, current verified phone linkage, opt-out and quiet-hour checks, and a configured approved template. `DAILY_BRIEFING_TEMPLATE_NAME` and `WEEKLY_SUMMARY_TEMPLATE_NAME` are blank by default, so scheduled summary delivery is suppressed until an approved template is configured. No live Meta request is made by the smoke test.

Run the summary smoke locally and, only when needed, against a separately named and confirmed test database:

```powershell
python scripts/test_academic_summaries.py
python scripts/test_academic_summaries.py --mongo-test-db studypilot_phase6c_test --debug
python -m pytest -q
```

The MongoDB smoke uses at least 15-second connection and server-selection timeouts, one stable owner ID for each synthetic run, and owner-scoped cleanup of only its summary and scheduler records. It does not enqueue an outgoing message or contact WhatsApp.

### Persistent student memory and academic progress (Phases 7A/7B)

Verified internal agent sessions now use MongoDB collections `student_agent_memory` and `student_memory_facts`. Conversation memory contains a bounded set of short assistant response turns, the pending validated operation/clarification, and a previously resolved task reference. It does not retain raw student messages. A unique `(student_id, scope_hash)` index scopes conversation state; a version check prevents stale concurrent writers from replacing newer state. Expiring entries have TTL indexes, and reads also check expiration so MongoDB TTL cleanup delay does not make expired context usable.

Structured facts use `student_memory_facts`. Supported kinds are learning preferences, preferred study duration, subject preferences, difficult subjects, academic goals, relevant context, and pending clarifications. Entries distinguish `explicit_student`, `derived_behavior`, and `authorized_record` provenance and keep a source reference and timestamps. Derived observations require an explicit confidence value and are never inferred automatically by this phase. Repeating the same kind/source reference is idempotent. Corrections use state versions; deletion is scoped to the verified student. Retrieval is bounded by `AGENT_MEMORY_CONTEXT_LIMIT`, first ranks simple lexical matches, then uses recency and stable ID tie-breaking. Retention and capacity are controlled by `AGENT_MEMORY_RETENTION_DAYS`, `AGENT_MEMORY_MAX_ENTRIES`, and `AGENT_MEMORY_TURN_LIMIT`. Only verified identity context supplies the owner ID; memory is not sent to Gemini and cannot grant authorization.

Progress analytics reuse `academic_records` and saved `study_plans` current/history snapshots. Session IDs are deduplicated across plan versions, preferring the current copy. The read-only `view_progress` tool accepts `daily`, `weekly`, or `monthly`, uses the student's IANA timezone, and receives its owner solely from verified dispatcher context. No new public API was added.

Metric formulas:

- **Period boundaries:** daily is the student's current local calendar day; weekly is Monday through the current local date (week-to-date); monthly is the first day through the current local date. Timestamp comparisons use local midnight boundaries converted to UTC.
- **Completed tasks/assignments:** active, non-deleted records whose status is `completed` and whose explicit `completed_at` falls inside the reporting period.
- **Pending/overdue:** current active non-completed records; overdue means a recorded due date before the student's current local date.
- **Completion rate:** task and assignment records with a due date inside the reporting period that were completed by the period's end, divided by all active task and assignment records due in that period. It is unavailable when the denominator is zero or a completed denominator record lacks `completed_at`.
- **Planned minutes:** planned durations of unique sessions scheduled during the period. **Actual logged minutes:** only explicit `actual_completed_minutes` for unique completed sessions with `completed_at` during the period. Unknown actual time remains unavailable.
- **Completed/skipped sessions:** unique sessions scheduled during the reporting period with the corresponding explicit state.
- **Subject duration:** planned minutes by subject for period-scheduled sessions and explicit logged actual minutes by subject for period-completed sessions.
- **Consistency and streaks:** active days are local dates with an explicitly completed session and completion timestamp. Consistency is active days divided by calendar days in the period. Current streak counts backward from today; longest streak uses all retained deduplicated session history. These measure recorded engagement, not subject mastery.
- **Estimated versus actual:** when a completed session has a source record ID and explicit actual duration, that logged time is shown beside the source task/assignment's estimate. This is recorded study time and does not claim actual task duration or academic outcome.

Missing logs and history are reported as limitations. The service does not infer grades, mastery, completed work, or study time. Memory facts and progress are not sent to Gemini, and this work does not connect the agent to live WhatsApp processing.

Offline tests and smoke command:

```powershell
python -m pytest -q
python scripts/test_student_progress.py --debug
```

An isolated MongoDB smoke requires a separate database name containing `test`, `dev`, or `sandbox`, different from `MONGODB_DB_NAME`, and both `--confirm` plus exact interactive confirmation. It uses 15-second connection and server-selection timeouts, a stable synthetic owner ID for that database, and cleanup restricted to that marked owner and the smoke operation ID. Never target a live database.

```powershell
python scripts/test_student_progress.py --mongo-test-db studypilot_phase7_test --confirm --debug
```

`AGENT_MEMORY_TURN_LIMIT`, `AGENT_MEMORY_RETENTION_DAYS`, `AGENT_MEMORY_MAX_ENTRIES`, and `AGENT_MEMORY_CONTEXT_LIMIT` are optional limits with safe defaults shown in `.env.example`. TTL deletion is asynchronous in MongoDB, so application reads enforce expiration independently. The present internal memory service has no user-facing correction/deletion conversation or HTTP route; its owner-scoped service methods are available for a later authenticated UX. Permanent deletion also requires considering backups and retention obligations.

### Adaptive scheduling and academic recommendations (Phases 7C/7D)

Adaptive previews wrap the deterministic Phase 5 planner. The ordinary constraints, source freshness digest, owner scope, plan version checks, session history, and explicit confirmation remain in the planner and save path. Adaptive results are proposals embedded in the preview; they never replace a confirmed plan before the existing confirmation succeeds.

`AdaptiveSchedulingService` reads deduplicated current/history sessions within `ADAPTIVE_OBSERVATION_WINDOW_DAYS` (default 90). Only explicitly completed sessions with both planned duration and logged actual duration contribute to duration calibration. The recency weight for an observation aged `d` days is `exp(-ln(2) * d / ADAPTIVE_HALF_LIFE_DAYS)`. The weighted mean of `actual_minutes / planned_minutes` is used only when there are at least `ADAPTIVE_MIN_SESSION_SAMPLES` unique observations (default 3). That ratio is clamped to `1 ± ADAPTIVE_MAX_ADJUSTMENT_PERCENT` (default 20%). Insufficient samples leave the original planner settings unchanged.

The bounded ratio adjusts the planner's session block and, when the ratio is below 1, reduces the proposal's target minutes; user supplied availability remains a hard ceiling. Per-subject estimates are adjusted only when that subject meets the same minimum sample count, and only inside the preview—the academic source records are not changed. Explicit preferred-session duration is honored within the same adjustment bound and 20–90 minute planner range. Explicit student-declared difficult subjects and subject preferences feed the existing deterministic high-priority input. Skipped sessions are available to recommendations as unfinished work but do not count as completed-duration evidence. Missing logs contribute no negative evidence. No adjustment claims mastery or ability.

`AcademicRecommendationService` creates structured, timestamped suggestions from active academic records, deduplicated plan sessions, progress metrics, and explicit student memory. It covers due assignments/exams, upcoming commitments, recorded consistency, explicitly declared difficult subjects, skipped/past pending sessions, and sufficiently sampled due-item completion data from fully elapsed dates in the configured observation window. A low completion rate is described only as a recorded workload pattern. It is never treated as proof of poor ability. Recommendation rank is `0.50 × urgency + 0.30 × relevance + 0.20 × evidence strength`, with deterministic ID tie-breaking. Stable owner-scoped recommendation IDs and accepted/dismissed/corrected feedback prevent the same suggestion from being repeated after feedback. Feedback is persisted in `student_recommendation_feedback` under a unique `(student_id, recommendation_id)` index and updates use an expected state version. Feedback methods require verified identity and validate that the recommendation is currently available to that student.

Recommendations are included in adaptive plan previews, `view_progress`, daily briefings, and weekly summaries. They are labelled as suggestions, not completed actions. The existing `AgentOrchestrator` exposes the validated internal recommendation service for accept/dismiss/correct handling; no new public route or intent was added. Calculations and ranking are deterministic and independent of Gemini. Student IDs are supplied by verified application context, not generated by a model. Student memory and WhatsApp content are not sent to Gemini, and the live WhatsApp worker remains disconnected from AI orchestration.

Adaptive controls in `.env.example` are `ADAPTIVE_OBSERVATION_WINDOW_DAYS`, `ADAPTIVE_HALF_LIFE_DAYS`, `ADAPTIVE_MIN_SESSION_SAMPLES`, `ADAPTIVE_MIN_COMPLETION_SAMPLES`, `ADAPTIVE_MAX_ADJUSTMENT_PERCENT`, and `ACADEMIC_RECOMMENDATION_LIMIT`.

```powershell
python -m pytest -q
python scripts/test_adaptive_learning.py --debug
```

The optional Mongo smoke requires an isolated database name containing `test`, `dev`, or `sandbox`, different from `MONGODB_DB_NAME`, plus `--confirm` and exact interactive confirmation. It uses 15-second connection and server-selection timeouts, a stable database-derived synthetic owner ID, and owner-scoped cleanup of only the marked fixture's memory, feedback, academic, plan, and student documents. It does not contact WhatsApp or an LLM.

```powershell
python scripts/test_adaptive_learning.py --mongo-test-db studypilot_phase7d_test --confirm --debug
```

Recommendations currently have no conversational feedback commands or user-facing API; the validated internal feedback service is ready for an authenticated interface. Current recommendation ranking uses fixed documented weights and does not learn model parameters. Duration calibration depends on explicitly logged completed-session durations; with limited or missing history, the original deterministic schedule is used.

### WhatsApp academic-agent integration (Phase 8A)

The existing incoming worker now composes `AcademicAgentFactory` behind the existing webhook and durable message pipeline. The webhook still only authenticates, validates account scope, and persists events. The incoming worker identifies the sender again at processing time; only a currently verified identity can reach the agent or read student-owned context. Unknown senders remain in the existing registration flow, and an existing phone-number profile match without verified linkage receives no academic data. STOP and START are handled before agent dispatch, opt-out is checked before any agent call, and CANCEL/RESTART/CONFIRM remain deterministic commands inside the orchestrator.

Agent conversation state uses the persistent, bounded `student_agent_memory` store and a hash of the WhatsApp business account, receiving phone ID, scoped sender identity, and verified student. Clarifications and confirmation grants therefore remain scoped through worker restarts. Confirmed mutations retain the existing operation ID and tool-level idempotency. A bounded receipt keyed by the real incoming WhatsApp message ID is persisted with the agent state, so a worker retry can return the prior response rather than consume a confirmation twice. Replies are inserted into the existing durable outgoing outbox with the original incoming message ID; the outbox and outgoing worker keep the existing recipient, identity, allowlist, opt-out, template/window, synthetic-source, and live-delivery checks.

Agent routing and provider data use are separate gates:

- `WHATSAPP_AGENT_ENABLED=false` leaves the production worker on its prior registration and deterministic system-command path.
- `WHATSAPP_AGENT_EXTERNAL_AI_ENABLED=false` prevents non-synthetic WhatsApp text from reaching Gemini even when `AI_ENABLED=true`. Synthetic smoke tests can still inject mock classifiers and synthetic prompts.
- Enabling external WhatsApp AI requires the agent gate, a live runtime, complete AI provider configuration, and `AI_TEST_MODE=false`. Those settings are not approval to use a provider. Before enabling, review provider data-handling terms, permitted use, retention/training behavior, regional processing, student notice/consent, institutional policy, and applicable privacy obligations. No real WhatsApp or student data was sent to Gemini during Phase 8A.

`AI_ENABLED` controls provider availability, not permission to transmit WhatsApp content. Do not set the external-data gate until that review is complete. With external classification unavailable, exact deterministic read commands remain available for `TASKS`, `ASSIGNMENTS`, `EXAMS`, `PROGRESS` (or `DAILY PROGRESS` / `MONTHLY PROGRESS`), and `REMINDERS`; these call the same validated owner-scoped read tools without an LLM. `HELP`, `STOP`, `START`, registration commands, cancellation, and confirmation are also deterministic. Mutating academic tool calls still require the existing argument-bound, student-bound, expiring confirmation.

Verified users can use `MEMORY` / `MEMORY VIEW`, `MEMORY CORRECT <memory-id> value=<text>`, `MEMORY CORRECT <memory-id> subject=<text>`, `MEMORY CORRECT <memory-id> duration_minutes=<minutes>`, and `MEMORY DELETE <memory-id>`. Recommendation controls are `RECOMMENDATIONS` and `RECOMMENDATION <recommendation-id> ACCEPT|DISMISS|CORRECT <assumption>`. Feedback uses the existing validated, student-scoped services; accepting a recommendation does not complete a task. IDs are opaque service-issued references, not authorization. All actions are refused without current verified identity.

Runtime processes remain separate; Phase 8A adds no service:

```powershell
uvicorn app.main:app --host 127.0.0.1 --port 8000
uvicorn app.webhook_main:app --host 0.0.0.0 --port 8001
python -m app.workers.whatsapp_worker
python -m app.workers.whatsapp_outgoing_worker
python -m app.workers.scheduler_worker
```

The public webhook process still exposes only the webhook route. Do not expose the main backend's unauthenticated student CRUD API publicly. Outgoing delivery remains disabled by default; Phase 8A does not send Meta requests, create a tunnel, deploy, or enable live delivery.

Offline checks and the synthetic end-to-end suite:

```powershell
python -m pytest -q
python scripts/test_end_to_end.py --offline --debug
python -m pip check
git diff --check
```

The smoke suite uses synthetic data and mocked identity/agent/provider boundaries; it never contacts Meta or Gemini. An optional MongoDB check requires a separately named database containing `test`, `dev`, or `sandbox`, different from `MONGODB_DB_NAME`, plus `--confirm` and exact interactive confirmation. Connection and server-selection timeouts are each at least 15 seconds. It writes only an owner-marked document in `phase8_end_to_end_fixtures` and removes only that exact synthetic marker. It does not run the application against student records or enable live outbound delivery:

```powershell
python scripts/test_end_to_end.py --mongo-test-db studypilot_phase8a_test --confirm --debug
```

This checkpoint does not run live registration or academic journeys against Atlas, approve real student data for Gemini, or enable WhatsApp delivery. Full privacy review, live identity-link verification, template approval, operator observability, and production deployment remain outside this checkpoint.
