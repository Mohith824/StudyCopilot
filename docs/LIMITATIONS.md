# Known limitations and recommended next work

## Not production-ready

- Student CRUD endpoints in the main app are unauthenticated. The main service must stay private; authentication, authorization, rate limits and audit trails are required before public access.
- Gemini API additional terms prohibit API clients directed toward or likely accessed by under-18s. StudyPilot's academic audience may include minors. External AI remains disabled until eligibility and privacy review; consent does not override provider terms.
- Positive WhatsApp opt-in evidence is not a complete durable consent ledger. Proactive notification delivery must remain off until consent provenance, purpose, recipient scope and opt-out auditability are established.
- Template names can be configured but approval and content-variable validity are not verified automatically.
- Retention and user deletion are incomplete for several academic, message, identity, delivery and backup records. TTL indexes are limited and asynchronous. Define lawful retention periods and operational delete/export procedures.
- No public ingress, DNS, TLS certificate, Meta app review, template approval, sender quality or production permission was provisioned or tested.
- Offline tests and local Mongo smoke tests do not verify production outage recovery, capacity, backups, restore, alerting, incident response or real provider delivery.
- Delivery status storage and outbox retries cannot guarantee exactly-once external sends where provider acceptance is uncertain. Operator review is needed before retrying ambiguous outcomes.
- Worker loops continue after iteration errors and now log only safe exception categories. Production still needs monitoring, alerting and operational dashboards.
- Conversation/plan history and several user-owned records can grow over time. Retention and archival policy remains a product decision.
- External student data is never intended for Gemini in this phase. Future use needs data minimization, verified eligibility, consent/notice where applicable, service-tier and region review, and a provider contract review.

## Recommended order

1. Keep test and live credentials, databases, webhook deployments and recipient allowlists isolated.
2. Add authenticated staff/student API access before exposing any student endpoint.
3. Design durable consent/opt-in evidence and data export/deletion lifecycle, including backups.
4. Recheck current Meta and Gemini terms, local education/privacy/age laws and product eligibility with qualified reviewers.
5. Add production observability, SLOs, security incident/secret rotation procedure, backup restore exercises and worker queue operations.
6. Conduct a controlled test-number run with one approved recipient and synthetic academic records; review all suppression and opt-out cases before considering any wider release.
7. Revisit external AI only if an eligible provider/use case remains after age, data and privacy review.
