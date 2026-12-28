# Testing

Automated tests use synthetic inputs and doubles by default. They do not contact Meta, send WhatsApp messages, or call Gemini.

```powershell
python -m pytest -q
python scripts/test_end_to_end.py --offline
python scripts/test_ai_intents.py
python scripts/test_ai_agent.py
python scripts/test_academic_management.py
python scripts/test_study_planning.py
python scripts/test_adaptive_learning.py
python scripts/test_student_progress.py
python scripts/test_reminders.py
python scripts/test_academic_summaries.py
python scripts/check_readiness.py --configuration-only
python -m pip check
git diff --check
docker compose -f compose.yaml config -q
```

The offline end-to-end script runs the synthetic integration set. Standalone smoke scripts exercise individual components. Configuration-only readiness does not check MongoDB connectivity. Docker Compose `config -q` validates YAML/interpolation but does not build an image or start a process.

Optional Gemini intent/agent live modes make external requests only after their own explicit flag and confirmation. Do not run them with private student data, and do not use the Gemini API if the intended API client is directed toward or likely accessed by under-18s. An isolated MongoDB smoke requires an explicitly named test/dev database and, in scripts that mutate, exact interactive confirmation. Never use the live database or real student records for smoke cleanup. Mongo smoke scripts use owner/run-scoped synthetic identifiers and must not drop collections.

This phase ran the full suite and offline scripts only. It did not run `--check-mongodb`, a Meta request, Gemini request, live send, deployment, or public tunnel.
