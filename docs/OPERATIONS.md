# Installation, configuration, runtime, and deployment

## Windows PowerShell installation

```powershell
cd D:\StudyCopilot
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Keep `.env` out of source control and do not share it. The repository's actual private `.env` is intentionally not included in this change. Use separate test and live credential sets and different MongoDB database names/users. The example defaults to a test database name and fail-closed integration flags.

## Environment variables

Every app setting is listed below. Blank optional strings mean unconfigured. Booleans shown as `false` are intentionally fail-closed.

| Variable | Default / purpose |
| --- | --- |
| `APP_NAME` | `StudyPilot`; API metadata. |
| `APP_VERSION` | `0.1.0`; API metadata. |
| `APP_DESCRIPTION` | API description. |
| `MONGODB_URI` | unset; Atlas URI. Required for DB-backed routes/workers. Never print it. |
| `MONGODB_DB_NAME` | `studypilot`; selected database. Use isolated test/live names. |
| `WHATSAPP_ACCESS_TOKEN` | unset; Cloud API credential (`SecretStr`). |
| `WHATSAPP_PHONE_NUMBER_ID` | unset; receiving/sending phone ID. |
| `WHATSAPP_BUSINESS_ACCOUNT_ID` | unset; account scope. |
| `WHATSAPP_VERIFY_TOKEN` | unset; operator-chosen webhook handshake secret (`SecretStr`). |
| `WHATSAPP_APP_SECRET` | unset; webhook HMAC key (`SecretStr`). |
| `WHATSAPP_API_VERSION` | unset; Graph API version segment. |
| `WHATSAPP_HTTPX_TRUST_ENV` | `false`; whether HTTPX reads proxy-related environment configuration. TLS certificate verification remains explicitly enabled. |
| `WHATSAPP_WORKER_POLL_INTERVAL_SECONDS` | `1`; incoming worker poll interval. |
| `WHATSAPP_WORKER_LEASE_SECONDS` | `60`; incoming claim lease. |
| `WHATSAPP_WORKER_MAX_ATTEMPTS` | `5`; incoming retry bound. |
| `WHATSAPP_WORKER_RETRY_BASE_SECONDS` | `2`; incoming exponential retry base. |
| `WHATSAPP_WORKER_RETRY_MAX_SECONDS` | `300`; incoming retry cap. |
| `WHATSAPP_CONVERSATION_EXPIRATION_SECONDS` | `86400`; conversation idle expiry. Unresolved registration finalization is preserved by its recovery marker. |
| `WHATSAPP_AUTOMATIC_REPLIES_ENABLED` | `false`; reply processing gate. |
| `WHATSAPP_LIVE_OUTGOING_DELIVERY_ENABLED` | `false`; final live-send gate. |
| `WHATSAPP_OUTGOING_TEST_MODE` | `true`; suppresses real sends. |
| `WHATSAPP_OUTGOING_RECIPIENT_ALLOWLIST` | empty; comma-separated international digits for explicit live recipients. |
| `WHATSAPP_OUTGOING_WORKER_POLL_INTERVAL_SECONDS` | `1`; outgoing poll interval. |
| `WHATSAPP_OUTGOING_WORKER_LEASE_SECONDS` | `60`; outgoing claim lease. |
| `WHATSAPP_OUTGOING_WORKER_MAX_ATTEMPTS` | `5`; outgoing retry bound. |
| `WHATSAPP_OUTGOING_RETRY_BASE_SECONDS` | `10`; outgoing exponential retry base. |
| `WHATSAPP_OUTGOING_RETRY_MAX_SECONDS` | `300`; outgoing retry cap. |
| `WHATSAPP_SUPPORT_CONTACT` | unset; support/escalation contact. |
| `WHATSAPP_RUNTIME_ENVIRONMENT` | `test`; validated `test` or `live` environment label. |
| `WHATSAPP_LIVE_DATABASE_NAME` | unset; exact DB name expected for live sending. |
| `WHATSAPP_LIVE_DELIVERY_OPERATOR_CONFIRMED` | `false`; explicit live dispatch operator gate. |
| `WHATSAPP_AGENT_ENABLED` | `false`; WhatsApp academic agent routing. |
| `WHATSAPP_AGENT_EXTERNAL_AI_ENABLED` | `false`; forwarding eligible content to external AI. Requires independent review gates. |
| `AI_ENABLED` | `false`; provider configuration gate. |
| `AI_PROVIDER` | `gemini`; provider-neutral classifier selection. |
| `AI_TEST_MODE` | `true`; prevents use of a real Gemini transport. |
| `AI_API_CLIENT_AGE_ELIGIBLE` | `false`; explicit documented assertion that the intended API client meets current age restrictions. |
| `AI_EXTERNAL_DATA_REVIEWED` | `false`; explicit provider data-use/privacy/region review gate. |
| `GEMINI_API_KEY` | unset; Gemini credential (`SecretStr`). |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite`; configurable model name. |
| `AI_REQUEST_TIMEOUT_SECONDS` | `20`; request deadline. |
| `AI_MAX_RETRIES` | `1`; bounded provider retries. |
| `AI_MAX_OUTPUT_TOKENS` | `512`; output cap. |
| `AGENT_MEMORY_TURN_LIMIT` | `6`; bounded conversation turns. |
| `AGENT_MEMORY_RETENTION_DAYS` | `90`; structured fact retention. |
| `AGENT_MEMORY_MAX_ENTRIES` | `100`; per-student fact cap. |
| `AGENT_MEMORY_CONTEXT_LIMIT` | `8`; retrieved fact cap. |
| `ADAPTIVE_OBSERVATION_WINDOW_DAYS` | `90`; learning observation window. |
| `ADAPTIVE_HALF_LIFE_DAYS` | `30`; exponential recency half-life. |
| `ADAPTIVE_MIN_SESSION_SAMPLES` | `3`; adaptation sample threshold. |
| `ADAPTIVE_MIN_COMPLETION_SAMPLES` | `5`; recommendation historical sample threshold. |
| `ADAPTIVE_MAX_ADJUSTMENT_PERCENT` | `20`; bounded duration adjustment. |
| `ACADEMIC_RECOMMENDATION_LIMIT` | `5`; max recommendations. |
| `SCHEDULER_POLL_INTERVAL_SECONDS` | `2`; scheduler loop interval. |
| `SCHEDULER_JOB_BATCH_SIZE` | `25`; per-loop scan/dispatch batch. |
| `SCHEDULER_MAX_ATTEMPTS` | `5`; durable job retry bound. |
| `SCHEDULER_LEASE_SECONDS` | `60`; scheduler claim lease. |
| `SCHEDULER_RETRY_BASE_SECONDS` | `10`; retry backoff base. |
| `SCHEDULER_RETRY_MAX_SECONDS` | `900`; retry cap. |
| `REMINDER_ASSIGNMENT_LEAD_MINUTES` | `1440`; assignment reminder lead time. |
| `REMINDER_EXAM_LEAD_MINUTES` | `4320,1440`; comma-separated exam lead times. |
| `REMINDER_STUDY_SESSION_LEAD_MINUTES` | `15`; session reminder lead time. |
| `REMINDER_DATE_ONLY_LOCAL_TIME` | `09:00`; local default for date-only reminder timing. |
| `REMINDER_CATCHUP_WINDOW_MINUTES` | `120`; maximum late reminder dispatch window. |
| `REMINDER_TEMPLATE_NAME` | empty; approved template name required for scheduled notices. |
| `REMINDER_TEMPLATE_LANGUAGE` | `en_US`; configured template locale. |
| `ACADEMIC_SUMMARY_CATCHUP_WINDOW_MINUTES` | `120`; summary dispatch catch-up window. |
| `DAILY_BRIEFING_TEMPLATE_NAME` | empty; approved daily summary template. |
| `WEEKLY_SUMMARY_TEMPLATE_NAME` | empty; approved weekly summary template. |
| `ACADEMIC_SUMMARY_TEMPLATE_LANGUAGE` | `en_US`; summary template locale. |
| `WEBHOOK_BIND_ADDRESS` | `127.0.0.1`; Compose host binding for webhook only; set through deployment ingress planning, not to expose the main API. |

Secrets and example credentials must never be copied into logs, screenshots or issue reports. Rotate exposed credentials. `WHATSAPP_RUNTIME_ENVIRONMENT=live` must use a distinct live database and production credentials. Do not switch a test database to live through a single flag.

## Readiness

```powershell
python scripts/check_readiness.py --configuration-only
python scripts/check_readiness.py --check-mongodb
```

The default is configuration-only: it does not ping MongoDB and never contacts Meta/Gemini. The explicit Mongo option does a read-only ping with 15-second driver timeouts. `CONFIGURED` means values exist, not that credentials or provider connectivity work. Template presence does not mean provider approval. No command sends a message or invokes Gemini.

## Start and stop local processes

Open a separate PowerShell terminal for each process (activate `.venv` in each):

```powershell
# Main private/development API, port 8000
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000

# Webhook-only app, port 8001
python -m uvicorn app.webhook_main:app --reload --host 127.0.0.1 --port 8001

# Durable incoming-message worker
python -m app.workers.whatsapp_worker

# Durable outgoing-message worker
python -m app.workers.whatsapp_outgoing_worker

# Scheduler worker
python -m app.workers.scheduler_worker
```

Stop a foreground process with `Ctrl+C`; workers handle termination signals and close their Mongo client. Optional local manager scripts are explicitly invoked and never run at import/startup:

```powershell
.\scripts\start_local_demo.ps1
.\scripts\stop_local_demo.ps1
```

The start script refuses non-test runtime, disabled outgoing test mode, live delivery, or external WhatsApp AI. It binds both web apps to loopback and writes logs/PIDs under ignored `.local-demo`. The stop script checks PID, interpreter path, project path and command before terminating, to avoid stopping a reused unrelated PID. Review its output and logs; it does not create a tunnel.

Health endpoints: `/health` is liveness. Main app `/health/db` is database readiness. The webhook app has no additional public health route; Compose uses a TCP listener check so the webhook route surface stays exactly the webhook endpoints.

## Deployment preparation

Docker Compose reuses MongoDB Atlas and defines five processes. It does not start anything until an operator runs Compose. Only `webhook` has a host port mapping; default binding is `127.0.0.1:8001`. `main-api` is internal-only (Compose `expose`, no host `ports`). Do not publish or proxy that service. Keep all workers private. The webhook must sit behind a stable HTTPS reverse proxy/ingress for Meta; configure the exact callback URL, verify token, subscription fields and Graph API credentials in Meta after a separate approval review.

```powershell
# Validate merged Compose configuration only; this does not start services.
docker compose -f compose.yaml config -q

# Explicit operator action to build/start the defined local stack (not part of readiness check).
docker compose -f compose.yaml up --build -d
docker compose -f compose.yaml ps
docker compose -f compose.yaml logs --tail 100 webhook incoming-worker outgoing-worker scheduler-worker
docker compose -f compose.yaml down
```

Compose reads `.env` only at runtime if it exists; the Dockerfile does not copy `.env` into the image and `.dockerignore` excludes it. For production, prefer the platform's secret manager over a file. Restrict Atlas network access to known egress ranges, enforce TLS and least-privilege DB roles, back up before migrations, and verify backup restoration. Use separate test/live apps, credentials, recipient allowlists and database names.

Rollback: stop the affected Compose stack, restore the previously reviewed image/configuration, keep the main API private, rotate any compromised keys, and inspect durable outbox/worker state before resuming dispatch. Never blindly replay uncertain outbound operations; a provider may have accepted a send before a timeout.

No image is published, stack is deployed, or cloud resource is created as part of this phase.
