# Controlled demonstration checklist

This is a manual plan, not authorization to send messages or expose services. Start with synthetic fixtures and an isolated test database. Never fabricate a Meta event or modify timestamps to bypass policy windows.

## A. Mocked and offline checks

1. Run `python -m pytest -q` and the offline commands in [Operations](OPERATIONS.md).
2. Run `python scripts/check_readiness.py`; verify it makes no network call and prints no credential value.
3. Run agent, academic, planning, progress, reminder, summary, adaptive and end-to-end smoke scripts in their offline mode.
4. Verify test doubles cover signature rejection, duplicate webhook delivery, claim leases, stale versions, identity scoping, confirmation expiry, synthetic-source suppression, STOP, and unavailable external tools.
5. Keep `WHATSAPP_RUNTIME_ENVIRONMENT=test`, `WHATSAPP_OUTGOING_TEST_MODE=true`, live delivery false, AI test mode true, external WhatsApp AI false, age eligibility false and data review false.

## B. Deterministic isolated live checks (only after operator approval)

Prerequisites: a dedicated Meta test app/number and approved recipient, test-only credentials, an isolated test Atlas database, secured secret transfer, a stable HTTPS ingress to port 8001, and no route from the public internet to port 8000.

1. In Meta, configure the test phone number and exact webhook callback URL `https://<approved-host>/api/webhooks/whatsapp`; set the matching test verification token and subscribe only required webhook fields.
2. Use Meta's verification flow. Check that GET returns the challenge, then confirm no other webhook routes or docs are exposed on the webhook-only service.
3. Send an actual incoming message from the explicitly approved test recipient. Confirm raw signature authentication, account/phone scope, storage, synthetic marker, duplicate behavior and worker status using safe internal tools. Do not paste body or personal details into logs.
4. Exercise deterministic `HELP`, registration and identity-verification commands in the isolated test environment. Confirm a phone match alone cannot expose records; verify the explicit independent identity flow and revocation.
5. Test academic task/assignment/exam create/list/update flows and confirm every mutation before storage. Verify owner scoping and duplicate replay behavior.
6. Preview and confirm a study plan; verify timezone, source IDs, persisted version, historical record and unscheduled work. View progress and summaries without interpreting engagement as mastery.
7. Check reminders, summaries, template approval status and per-recipient opt-in before dispatch. A template field must not be considered approval. For every opted-out recipient, verify STOP suppresses queued and future sends; verify START only restores state through the explicit product policy.
8. If live outgoing delivery is separately approved, use test credentials, one allowlisted recipient and explicit operator confirmation. First inspect the pending outbox and provenance. Do not enable live delivery in a production database simply to exercise the pipeline.
9. Verify a real user message opens/resets the 24-hour customer-service window according to current Meta policy. Outside the window, only approved templates are eligible. Do not forge timestamps or events.
10. Stop workers gracefully and verify durable queue state before restarting. Record sanitized outcomes, not message contents or recipient numbers.

## C. External AI demonstration (separate gate; disabled by default)

Do not use real student/WhatsApp data. First establish that the intended API client is not directed toward or likely accessed by under-18s and that current Gemini terms, region, service tier and data-processing terms permit the intended use. For StudyPilot, this age-client requirement may make Gemini API use inappropriate. Consent alone does not clear that restriction. If a reviewed use is eligible, run only synthetic prompts, with `AI_TEST_MODE=false`, review attestations and separate explicit WhatsApp external-AI gate; do not combine this with a live-send test. Check output validation and provider refusal/failure handling. The safe default remains deterministic behavior.

## Demonstration classes

| Class | Uses network? | Real recipient/student data? | Allowed by default? |
| --- | --- | --- | --- |
| Unit/integration mocks | No | No; synthetic fixtures | Yes |
| Deterministic local app + isolated MongoDB | Atlas only if explicitly configured | Synthetic isolated fixtures | Operator-run only |
| Meta test-number delivery | Meta and approved test recipient | Test data only | No; requires separate operator action and safeguards |
| External Gemini test | Gemini API | Synthetic inputs only | No; policy/age/privacy review required |
| Production live operation | Meta, Gemini only if eligible, production DB | Potentially personal data | Not established by this phase |
