"""Offline synthetic StudyPilot integration smoke; optional isolated MongoDB check.

The offline path uses only synthetic inputs and test doubles. The opt-in Mongo path
checks isolated database connectivity and an owner-marked fixture lifecycle; it never
contacts Meta or an LLM and never reads or modifies student records.
"""

import argparse
import asyncio
import hashlib
import re
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest
from bson import ObjectId
from pymongo import AsyncMongoClient

from app.config import settings

FIXTURE_LABEL = "phase8a_end_to_end_synthetic"
OFFLINE_TESTS = [
    "tests/test_config.py",
    "tests/test_ai_intent_classifier.py",
    "tests/test_ai_agent.py",
    "tests/test_student_registration.py",
    "tests/test_whatsapp_agent_integration.py",
    "tests/test_whatsapp_conversations.py",
    "tests/test_whatsapp_identity_verification.py",
    "tests/test_whatsapp_outgoing_flow.py",
    "tests/test_whatsapp_storage.py",
    "tests/test_whatsapp_webhook.py",
    "tests/test_whatsapp_worker.py",
    "tests/test_academic_management.py",
    "tests/test_study_planning.py",
    "tests/test_adaptive_learning.py",
    "tests/test_student_memory_progress.py",
    "tests/test_reminders.py",
]


def stage(args, name, error=None):
    if not args.debug:
        return
    if error is None:
        print(f"PASS | {name}")
        return
    category = type(error).__name__
    code = getattr(error, "code", None)
    safe_code = f" code={code}" if isinstance(code, int) else ""
    frames = traceback.extract_tb(error.__traceback__) if error.__traceback__ else []
    location = ""
    if frames:
        frame = frames[-1]
        function = frame.name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", frame.name) else "unknown"
        location = f" file={Path(frame.filename).name} function={function} line={frame.lineno}"
    print(f"FAIL | {name} | {category}{safe_code}{location}")


async def isolated_mongo_smoke(args):
    name = args.mongo_test_db
    if name == settings.mongodb_db_name or not re.search(r"test|dev|sandbox", name, re.I):
        print("Refusing MongoDB smoke: use a separate test, dev, or sandbox database name.")
        return 2
    if not settings.mongodb_uri:
        print("MONGODB_URI is required for the confirmed isolated MongoDB smoke.")
        return 2
    expected = f"USE NON-PRODUCTION DATABASE {name}"
    if not args.confirm:
        print("No database access attempted. Re-run with --confirm and type:")
        print(expected)
        return 2
    if input(f"Type exactly '{expected}' to continue: ") != expected:
        print("Confirmation mismatch; no database access performed.")
        return 2

    client = AsyncMongoClient(
        settings.mongodb_uri,
        serverSelectionTimeoutMS=15000,
        connectTimeoutMS=15000,
        tz_aware=True,
    )
    database = client[name]
    owner = ObjectId(hashlib.sha256(f"{name}:{FIXTURE_LABEL}".encode()).hexdigest()[:24])
    fixtures = database["phase8_end_to_end_fixtures"]
    try:
        try:
            await client.admin.command("ping")
            stage(args, "Isolated MongoDB connection")
        except Exception as exc:
            stage(args, "Isolated MongoDB connection", exc)
            return 1
        try:
            existing = await fixtures.find_one({"_id": owner})
            if existing is not None and (existing.get("fixture_label") != FIXTURE_LABEL or existing.get("owner_id") != owner):
                raise RuntimeError("synthetic fixture ownership marker mismatch")
            if existing is None:
                await fixtures.insert_one({"_id": owner, "owner_id": owner, "fixture_label": FIXTURE_LABEL})
            stage(args, "Synthetic fixture ownership")
        except Exception as exc:
            stage(args, "Synthetic fixture ownership", exc)
            return 1
    finally:
        try:
            await fixtures.delete_one({"_id": owner, "owner_id": owner, "fixture_label": FIXTURE_LABEL})
            stage(args, "Owner-scoped synthetic cleanup")
        except Exception as exc:
            stage(args, "Owner-scoped synthetic cleanup", exc)
            return_code = 1
        else:
            return_code = 0
        await client.close()
    return return_code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="run the offline synthetic integration suites")
    parser.add_argument("--mongo-test-db", help="optional isolated MongoDB database (must contain test/dev/sandbox)")
    parser.add_argument("--confirm", action="store_true", help="require exact interactive database confirmation")
    parser.add_argument("--debug", action="store_true", help="print sanitized stage and failure location diagnostics")
    args = parser.parse_args()

    stage(args, "Synthetic journey: signed webhook, intake persistence, scoped routing, tool/confirmation, outbox and safeguards")
    result = pytest.main(["-q", *OFFLINE_TESTS])
    if result != pytest.ExitCode.OK:
        stage(args, "Offline integration suites", RuntimeError("one or more offline integration suites failed"))
        return int(result)
    stage(args, "Offline integration suites")
    if args.mongo_test_db:
        return asyncio.run(isolated_mongo_smoke(args))
    if not args.debug:
        print("Offline synthetic end-to-end smoke passed. No Meta or AI provider requests were made.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
