# Security and provider privacy

## Security controls in the application

- WhatsApp verification tokens and app/access secrets use `SecretStr`. The webhook authenticates the exact raw body with HMAC-SHA256 and a constant-time signature comparison, then validates account and receiving-phone scope before storage.
- Possession of the real app signing secret permits constructing a locally signed request. HMAC proves knowledge of the secret, not that Meta itself created the request. Keep signing credentials in a secret store and treat a compromised secret as an incident requiring rotation.
- Incoming/outgoing message IDs use unique indexes and idempotent storage. Workers claim durable work atomically with leases/tokens; stale claims cannot update newer claims. These measures do not guarantee exactly-once external delivery.
- Student records and academic operations are owner-scoped using server-side verified identity. A phone match is not verified ownership; business-scoped IDs are scoped to the configured WhatsApp business account. Identity links can be revoked.
- Gemini output is validated against typed intent/tool schemas. Model output cannot supply trusted student identity, arbitrary code, database queries or shell execution. Authorization and confirmations are enforced by application services.
- Mutations use operation IDs, explicit confirmation, expiry and optimistic version checks where implemented. Destructive or state-changing actions must remain bound to the authorized student and validated operation.
- Synthetic webhook records carry immutable non-live provenance. Outgoing eligibility separately checks provenance, fresh identity, configured live database, recipient allowlist, operator confirmation and stored recipient preferences.
- Logs added during this audit report operation and exception class only. Do not log tokens, full phone numbers, raw payloads, private message text, database URIs, or unfiltered provider errors.

## Unresolved application security work

The main FastAPI app's student CRUD routes are unauthenticated. Never publish that listener or route it through a public ingress. Add authentication, authorization, audit logs, rate limits and privacy review before exposing it. The webhook-only service does not add student CRUD routes. MongoDB network rules should allow only the deployed services and administrative network; use TLS certificate verification and least-privilege database users.

Notification preference records and `STOP`/`START` safeguards exist, but deployment still needs auditable evidence of positive WhatsApp opt-in, purpose, date, source, and scope before proactive messaging. A configured template name does not prove Meta approval. Do not queue/send notifications without approved templates and valid per-recipient opt-in. Respect opt-out immediately. Provide an understandable human escalation path if automated replies are enabled.

## Meta WhatsApp requirements to verify before use

The current [WhatsApp Business Messaging Policy](https://whatsappbusiness.com/policy/) requires permission/opt-in for subsequent messages, honoring opt-outs, approved templates to initiate conversations, and limits non-template free-form replies to the 24-hour customer service window after a user message. It also requires age/legal gating and protection of customer data. Automation within the service window must provide a clear, direct human escalation path. Verify current policy and applicable local law again before launch; policies and product behavior can change.

StudyPilot's intended scope is user-requested academic organization and study support. That describes the product intent; it does not establish Meta approval or remove platform eligibility, geographic, age, privacy or consent requirements. Do not use WhatsApp for unrelated outreach, purchased contact lists or messages without the required permission.

Use a Meta-approved template for business-initiated notifications outside the window. A template name in `.env` only configures the local route; it does not establish approval, locale correctness, variable matching, eligibility or recipient consent. Never forge events or manipulate timestamps to bypass the window.

## Gemini API provider requirements and data handling

The [Gemini API Additional Terms](https://ai.google.dev/gemini-api/terms) state that API users must be 18+, and API clients must not be directed toward or likely accessed by under-18 users. StudyPilot is an academic/student assistant and may be likely accessed by minors. A user's consent or guardian consent does not, by itself, override this API-client restriction. Keep `AI_API_CLIENT_AGE_ELIGIBLE=false` and `WHATSAPP_AGENT_EXTERNAL_AI_ENABLED=false` unless an authoritative product/legal review establishes that the intended API client is eligible and all applicable terms are met. Otherwise use deterministic in-process behavior or a separately reviewed eligible provider/product.

Google's [Gemini API terms and data use](https://ai.google.dev/gemini-api/terms) distinguish unpaid and paid services: unpaid prompts/responses may be used to improve products and may be reviewed by people, and sensitive/confidential/personal data should not be submitted to unpaid services. Paid-service treatment is different and includes its own data processing/legal terms; region availability and contractual terms must be checked. The code's AI gate is not a legal determination. Do not send real student memory, WhatsApp content, grades, identifiers, or academic records to Gemini during development. Synthetic examples only.

`AI_API_CLIENT_AGE_ELIGIBLE` and `AI_EXTERNAL_DATA_REVIEWED` are explicit fail-closed attestations, not proof or automatic compliance. They remain false by default. Enabling either requires a documented decision, eligible provider and deployment, privacy notice, data minimization, retention/deletion plan, regional review, and approved user-facing consent/notice flow. Do not put student messages into prompts until these controls are reviewed.

## Retention and deletion

Student memory uses configured expiration and a maximum entry count. Agent context is bounded. Several Mongo collections have no automated TTL/deletion mechanism. WhatsApp message bodies and sender identifiers are personal information; plans, academic records, reminders, summaries, identity links and delivery records may also be personal data. Define retention by purpose, backup expiry, access/export/correction/deletion workflow and legal hold behavior before production. Do not claim data is deleted merely because a source record is marked inactive or an in-memory context expires.
