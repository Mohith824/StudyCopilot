"""Explicit one-record live diagnostic for a fresh, authenticated HELP reply."""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pymongo import AsyncMongoClient
from pydantic import ValidationError

from app.config import Settings, settings
from app.database.student_repository import StudentRepository
from app.database.whatsapp_incoming_message_repository import WhatsAppIncomingMessageRepository
from app.database.whatsapp_outgoing_message_repository import (
    WhatsAppOutgoingMessageRepository,
    WhatsAppRecipientPreferenceRepository,
)
from app.database.whatsapp_student_identity_repository import WhatsAppStudentIdentityRepository
from app.services.phone_normalization import normalize_phone
from app.services.student_identification_service import StudentIdentificationService
from app.services.whatsapp_messaging_service import WhatsAppMessagingError, WhatsAppMessagingService
from app.services.whatsapp_outgoing_message_service import WhatsAppOutgoingMessageService

FRESHNESS_WINDOW = timedelta(minutes=15)
CONFIRMATION_TEXT = "SEND ONE TEST HELP REPLY"


class DiagnosticPreflightError(Exception):
    """Safe preflight rejection that contains no user data."""


def _temporary_live_config(base: Settings) -> Settings:
    if base.whatsapp_runtime_environment != "live" or base.whatsapp_outgoing_test_mode:
        raise DiagnosticPreflightError("an isolated live-mode test configuration is required")
    if base.whatsapp_live_outgoing_delivery_enabled:
        raise DiagnosticPreflightError("live dispatch gates must be off before this diagnostic starts")
    if base.whatsapp_live_delivery_operator_confirmed:
        raise DiagnosticPreflightError("operator live-delivery confirmation must be off before this diagnostic")
    if not base.whatsapp_live_database_name or base.mongodb_db_name != base.whatsapp_live_database_name:
        raise DiagnosticPreflightError("the configured database does not match the explicit live database name")
    safe_name = base.mongodb_db_name.casefold()
    if not re.search(r"(?:^|[_-])(test|sandbox|dev)(?:$|[_-]|[0-9])", safe_name):
        raise DiagnosticPreflightError("the diagnostic requires a separately named test, sandbox, or dev database")

    values = base.model_dump(mode="python")
    values.update(
        whatsapp_automatic_replies_enabled=True,
        whatsapp_live_outgoing_delivery_enabled=True,
        whatsapp_live_delivery_operator_confirmed=True,
    )
    try:
        return Settings(_env_file=None, **values)
    except ValidationError:
        raise DiagnosticPreflightError("live delivery configuration is incomplete or invalid") from None


def _is_fresh(timestamp: datetime | None, now: datetime) -> bool:
    return bool(
        timestamp is not None
        and timestamp.tzinfo is not None
        and timestamp.utcoffset() is not None
        and now - FRESHNESS_WINDOW <= timestamp.astimezone(timezone.utc) <= now
    )


async def _load_eligible_pair(outgoing_repository, incoming_repository, outgoing_id, config, now):
    message = await outgoing_repository.find_by_id(outgoing_id)
    if message is None:
        raise DiagnosticPreflightError("outgoing record was not found")
    if message.processing_status != "pending" or message.attempt_count != 0:
        raise DiagnosticPreflightError("outgoing record is not fresh and never-attempted")
    if message.source_type != "incoming_reply" or message.message_type != "text":
        raise DiagnosticPreflightError("outgoing record is not an incoming text reply")
    if message.business_account_id != config.whatsapp_business_account_id:
        raise DiagnosticPreflightError("outgoing record account scope does not match configuration")
    if message.receiving_phone_number_id != config.whatsapp_phone_number_id:
        raise DiagnosticPreflightError("outgoing record receiving-number scope does not match configuration")
    if message.synthetic_source or not message.normalized_destination:
        raise DiagnosticPreflightError("outgoing record has synthetic provenance or no eligible destination")
    if not _is_fresh(message.created_at, now):
        raise DiagnosticPreflightError("outgoing record is outside the 15-minute diagnostic freshness window")

    source = await incoming_repository.get_by_message_id(
        message.receiving_phone_number_id, message.source_incoming_message_id or ""
    )
    if source is None:
        raise DiagnosticPreflightError("authenticated source message was not found")
    if not source.source_authenticated or source.synthetic_source or source.identity_conflict:
        raise DiagnosticPreflightError("source message is not authenticated production provenance")
    if (source.message_type != "text" or (source.text_content or "").strip().upper() != "HELP"):
        raise DiagnosticPreflightError("source message is not a HELP command")
    if not _is_fresh(source.received_at, now) or not _is_fresh(source.original_message_timestamp, now):
        raise DiagnosticPreflightError("source message is outside the 15-minute diagnostic freshness window")
    if (
        source.business_account_id != message.business_account_id
        or source.receiving_phone_number_id != message.receiving_phone_number_id
        or not source.sender_phone_number
        or normalize_phone(source.sender_phone_number) != message.normalized_destination
        or source.original_message_timestamp != message.service_window_started_at
    ):
        raise DiagnosticPreflightError("source and outgoing provenance do not match")
    allowed = {
        normalize_phone(item.strip())
        for item in config.whatsapp_outgoing_recipient_allowlist.split(",")
        if item.strip()
    }
    if len(allowed) != 1:
        raise DiagnosticPreflightError("the diagnostic requires exactly one explicitly approved test recipient")
    if message.normalized_destination not in allowed:
        raise DiagnosticPreflightError("recipient is not in the configured approved test allowlist")
    return message


async def diagnose(outgoing_id: str, *, config: Settings = settings, confirm: bool = False) -> int:
    if not confirm:
        print("Refusing live diagnostic without --confirm.")
        return 2
    if not config.mongodb_uri:
        print("Preflight blocked: MongoDB configuration is missing.")
        return 2
    try:
        active_config = _temporary_live_config(config)
    except DiagnosticPreflightError as exc:
        print(f"Preflight blocked: {exc}")
        return 2

    if input(f"This permits one approved HELP reply. Type '{CONFIRMATION_TEXT}' to continue: ") != CONFIRMATION_TEXT:
        print("Cancelled; no outgoing record was claimed.")
        return 1

    client = None
    outgoing_service = None
    messaging = None
    active_config_for_cleanup = active_config
    try:
        client = AsyncMongoClient(
            active_config.mongodb_uri,
            serverSelectionTimeoutMS=15000,
            connectTimeoutMS=15000,
            tz_aware=True,
        )
        await client.admin.command("ping")
        database = client[active_config.mongodb_db_name]
        outgoing_repository = WhatsAppOutgoingMessageRepository(database)
        incoming_repository = WhatsAppIncomingMessageRepository(database)
        student_repository = StudentRepository(database)
        identity_repository = WhatsAppStudentIdentityRepository(database)

        now = datetime.now(timezone.utc)
        await _load_eligible_pair(
            outgoing_repository, incoming_repository, outgoing_id, active_config, now
        )
        preferences = WhatsAppRecipientPreferenceRepository(database)
        messaging = WhatsAppMessagingService(config=active_config)
        outgoing_service = WhatsAppOutgoingMessageService(
            outgoing_repository,
            preferences,
            incoming_repository,
            messaging,
            StudentIdentificationService(student_repository, identity_repository),
            config=active_config,
            worker_id=f"help-diagnostic-{uuid4().hex[:12]}",
        )
        processed = await outgoing_service.process_fresh_pending_message(outgoing_id, now=now)
        if not processed:
            print("No dispatch occurred: the record was no longer pending and never-attempted.")
            return 2

        error = messaging.last_error
        if error is not None:
            _print_meta_diagnostics(error)
        final = await outgoing_repository.find_by_id(outgoing_id)
        print(f"Outgoing result: {final.processing_status if final else 'unavailable'}")
        return 0 if final and final.processing_status == "accepted" else 1
    except DiagnosticPreflightError as exc:
        print(f"Preflight blocked: {exc}")
        return 2
    except Exception as exc:
        # Driver errors can contain connection data; only report their class.
        print(f"Diagnostic stopped safely ({type(exc).__name__}).")
        return 2
    finally:
        # The enabled configuration exists only for this one process call.
        active_config_for_cleanup.whatsapp_automatic_replies_enabled = False
        active_config_for_cleanup.whatsapp_live_outgoing_delivery_enabled = False
        active_config_for_cleanup.whatsapp_live_delivery_operator_confirmed = False
        if outgoing_service is not None:
            outgoing_service.config = config
        if messaging is not None:
            messaging._config = config
        if client is not None:
            try:
                await client.close()
            except Exception as exc:
                print(f"MongoDB client close reported {type(exc).__name__}; no error details were displayed.")
        print("Temporary live-delivery gates disabled; original settings restored and .env was not changed.")


def _print_meta_diagnostics(error: WhatsAppMessagingError) -> None:
    print("Meta rejected the diagnostic send. Sanitized response fields:")
    print(f"HTTP status: {error.http_status if error.http_status is not None else 'unavailable'}")
    print(f"Meta error code: {error.meta_error_code if error.meta_error_code is not None else 'unavailable'}")
    print(f"Meta error subcode: {error.meta_error_subcode if error.meta_error_subcode is not None else 'unavailable'}")
    print(f"Meta error message: {error.meta_error_message or 'unavailable'}")
    print(f"Meta error details: {error.meta_error_details or 'unavailable'}")
    print(f"Meta trace ID: {error.meta_trace_id or 'unavailable'}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outgoing-message-id", required=True,
                        help="exact outgoing ID for a fresh, authenticated HELP reply")
    parser.add_argument("--confirm", action="store_true", help="require an additional exact interactive confirmation")
    args = parser.parse_args()
    return asyncio.run(diagnose(args.outgoing_message_id, confirm=args.confirm))


if __name__ == "__main__":
    raise SystemExit(main())
