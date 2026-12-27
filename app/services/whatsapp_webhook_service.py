"""Pure helpers for authenticating and parsing WhatsApp webhook requests."""

import hashlib
import hmac
import json
from datetime import datetime, timezone

from pydantic import ValidationError

from app.schemas.whatsapp import (
    IncomingWhatsAppMessage,
    WhatsAppDeliveryStatus,
    WhatsAppWebhookPayload,
)


class InvalidWebhookPayload(ValueError):
    """Raised when a signed webhook body is not valid JSON or schema data."""


def verify_webhook_signature(raw_body: bytes, signature_header: str, app_secret: str) -> bool:
    """Verify Meta's sha256 HMAC against the exact request bytes."""
    if not signature_header.startswith("sha256="):
        return False
    supplied_digest = signature_header.removeprefix("sha256=")
    expected_digest = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(supplied_digest, expected_digest)


def parse_webhook_payload(
    raw_body: bytes,
) -> tuple[list[IncomingWhatsAppMessage], list[WhatsAppDeliveryStatus]]:
    """Parse all messages and delivery statuses without logging payload data."""
    try:
        payload = WhatsAppWebhookPayload.model_validate_json(raw_body)
    except (ValidationError, ValueError) as exc:
        raise InvalidWebhookPayload from exc

    messages: list[IncomingWhatsAppMessage] = []
    statuses: list[WhatsAppDeliveryStatus] = []
    for entry in payload.entry:
        for change in entry.changes:
            value = change.value
            phone_number_id = value.metadata.phone_number_id if value.metadata else None
            for message in value.messages:
                contact_matches = [
                    item for item in value.contacts
                    if message.from_ is not None and item.wa_id == message.from_
                ]
                contact = contact_matches[0] if len(contact_matches) == 1 else None
                message_user_ids = {
                    item for item in (message.from_user_id, message.user_id) if item
                }
                identity_conflict = len(contact_matches) > 1 or len(message_user_ids) > 1
                if message.from_ is not None and value.contacts and not contact_matches:
                    identity_conflict = True
                if contact and message_user_ids and contact.user_id and contact.user_id not in message_user_ids:
                    identity_conflict = True
                scoped_user_id = (
                    next(iter(message_user_ids)) if message_user_ids else (contact.user_id if contact else None)
                )
                messages.append(
                    IncomingWhatsAppMessage(
                        message_id=message.id,
                        business_account_id=entry.id,
                        sender_phone_number=message.from_,
                        business_scoped_user_id=None if identity_conflict else scoped_user_id,
                        message_type=message.type,
                        text_content=message.text.body if message.type == "text" and message.text else None,
                        timestamp=message.timestamp,
                        receiving_phone_number_id=phone_number_id,
                        identity_conflict=identity_conflict,
                    )
                )
            for status in value.statuses:
                statuses.append(
                    WhatsAppDeliveryStatus(
                        message_id=status.id,
                        status=status.status,
                        business_account_id=entry.id,
                        recipient_phone_number=status.recipient_id,
                        timestamp=status.timestamp,
                        receiving_phone_number_id=phone_number_id,
                    )
                )
    return messages, statuses


def original_message_datetime(timestamp: str | None) -> datetime | None:
    """Convert Meta's Unix-seconds timestamp to an aware UTC datetime."""
    if timestamp is None:
        return None
    try:
        return datetime.fromtimestamp(float(timestamp), tz=timezone.utc)
    except (ValueError, OverflowError, OSError) as exc:
        raise InvalidWebhookPayload from exc
