"""Safe dispatch policy for durable outgoing WhatsApp text messages."""

from datetime import datetime, timedelta, timezone
from datetime import time as local_time
import logging
from zoneinfo import ZoneInfo

from app.config import Settings, settings
from app.database.whatsapp_incoming_message_repository import WhatsAppIncomingMessageRepository
from app.database.whatsapp_outgoing_message_repository import (
    WhatsAppOutgoingMessageRepository,
    WhatsAppRecipientPreferenceRepository,
)
from app.services.phone_normalization import normalize_phone
from app.services.student_identification_service import StudentIdentificationService
from app.services.whatsapp_messaging_service import (
    WhatsAppAPIError,
    WhatsAppAuthenticationError,
    WhatsAppConfigurationError,
    WhatsAppInvalidRecipientError,
    WhatsAppMessagingService,
    WhatsAppRateLimitError,
    WhatsAppRequestTimeoutError,
    WhatsAppUnexpectedResponseError,
    WhatsAppNetworkError,
    WhatsAppPermissionError,
)

logger = logging.getLogger(__name__)


def _provider_diagnostic_args(error) -> dict[str, int | None]:
    return {
        "http_status": error.http_status,
        "meta_error_code": error.meta_error_code,
        "meta_error_subcode": error.meta_error_subcode,
    }


def _log_provider_rejection(error) -> None:
    logger.warning(
        "WhatsApp outgoing request failure (category=%s http_status=%s meta_error_code=%s meta_error_subcode=%s)",
        type(error).__name__, error.http_status, error.meta_error_code, error.meta_error_subcode,
    )


class WhatsAppOutgoingMessageService:
    def __init__(
        self,
        outgoing: WhatsAppOutgoingMessageRepository,
        preferences: WhatsAppRecipientPreferenceRepository,
        incoming: WhatsAppIncomingMessageRepository,
        messaging: WhatsAppMessagingService,
        identification: StudentIdentificationService,
        *,
        config: Settings = settings,
        worker_id: str = "outgoing-worker",
        reminders=None,
        identity_links=None,
        summaries=None,
        scheduled_source_validator=None,
        scheduled_summary_validator=None,
    ):
        self.outgoing = outgoing
        self.preferences = preferences
        self.incoming = incoming
        self.messaging = messaging
        self.identification = identification
        self.config = config
        self.worker_id = worker_id
        self.reminders = reminders
        self.identity_links = identity_links
        self.summaries = summaries
        self.scheduled_source_validator = scheduled_source_validator
        self.scheduled_summary_validator = scheduled_summary_validator

    async def process_one(self, *, now: datetime | None = None) -> bool:
        now = now or datetime.now(timezone.utc)
        await self.outgoing.reconcile_pending_delivery_status_events()
        await self.outgoing.recover_expired_leases(now=now)
        claimed = await self.outgoing.claim_next(
            self.worker_id,
            lease_seconds=self.config.whatsapp_outgoing_worker_lease_seconds,
            max_attempts=self.config.whatsapp_outgoing_worker_max_attempts,
            now=now,
        )
        if claimed is None:
            return False
        return await self._process_claimed(claimed, now)

    async def process_fresh_pending_message(self, outgoing_message_id: str, *, now: datetime | None = None) -> bool:
        """Atomically dispatch one never-attempted pending row without queue-wide maintenance."""
        now = now or datetime.now(timezone.utc)
        claimed = await self.outgoing.claim_fresh_pending_by_id(
            outgoing_message_id,
            self.worker_id,
            lease_seconds=self.config.whatsapp_outgoing_worker_lease_seconds,
            now=now,
        )
        if claimed is None:
            return False
        return await self._process_claimed(claimed, now)

    async def _process_claimed(self, claimed: dict, now: datetime) -> bool:
        from app.schemas.whatsapp_outgoing_message import WhatsAppOutgoingMessage

        message = WhatsAppOutgoingMessage.model_validate(claimed)
        token = message.claim_token or ""

        reason = await self._suppression_reason(message, now)
        if reason:
            await self.outgoing.mark_terminal(
                message.outgoing_message_id, token, "suppressed", reason, now=now
            )
            if message.source_type == "scheduled_notification" and message.scheduled_reminder_id and self.reminders is not None:
                await self.reminders.set_status(message.scheduled_reminder_id, "suppressed", reason)
            if message.source_type == "scheduled_notification" and message.scheduled_summary_id and self.summaries is not None:
                await self.summaries.set_status(message.expected_student_id or "", message.scheduled_summary_id, "suppressed", reason)
            return True

        try:
            recipient = (message.normalized_destination or "").removeprefix("+")
            if message.message_type == "template":
                meta_message_id = await self.messaging.send_template(
                    recipient, message.template_name or "", message.template_language_code,
                    message.template_components,
                )
            else:
                meta_message_id = await self.messaging.send_text(recipient, message.reply_content)
        except WhatsAppRateLimitError as exc:
            _log_provider_rejection(exc)
            if message.attempt_count >= self.config.whatsapp_outgoing_worker_max_attempts:
                await self.outgoing.mark_terminal(
                    message.outgoing_message_id, token, "failed", "rate_limit_exhausted", now=now,
                    **_provider_diagnostic_args(exc),
                )
            else:
                delay = min(
                    self.config.whatsapp_outgoing_retry_base_seconds * (2 ** (message.attempt_count - 1)),
                    self.config.whatsapp_outgoing_retry_max_seconds,
                )
                await self.outgoing.mark_retry(
                    message.outgoing_message_id,
                    token,
                    delay_seconds=delay,
                    error_code="rate_limited",
                    now=now,
                    **_provider_diagnostic_args(exc),
                )
            return True
        except (WhatsAppRequestTimeoutError, WhatsAppNetworkError, WhatsAppUnexpectedResponseError):
            await self.outgoing.mark_terminal(
                message.outgoing_message_id, token, "delivery_uncertain", "acceptance_uncertain", now=now
            )
            return True
        except (
            WhatsAppAuthenticationError, WhatsAppPermissionError, WhatsAppConfigurationError,
            WhatsAppInvalidRecipientError, WhatsAppAPIError,
        ) as exc:
            _log_provider_rejection(exc)
            await self.outgoing.mark_terminal(
                message.outgoing_message_id, token, "failed", "meta_request_rejected", now=now,
                **_provider_diagnostic_args(exc),
            )
            return True
        except Exception:
            # Unknown transport failures could occur after the request reached Meta.
            await self.outgoing.mark_terminal(
                message.outgoing_message_id, token, "delivery_uncertain", "acceptance_uncertain", now=now
            )
            return True

        accepted = await self.outgoing.mark_accepted(
            message.outgoing_message_id, token, meta_message_id, now=now
        )
        if accepted and message.scheduled_reminder_id and self.reminders is not None:
            await self.reminders.set_status(message.scheduled_reminder_id, "accepted", None)
        if accepted and message.scheduled_summary_id and self.summaries is not None:
            await self.summaries.set_status(message.expected_student_id or "", message.scheduled_summary_id, "accepted")
        return True

    async def _suppression_reason(self, message, now: datetime) -> str | None:
        if not self.config.whatsapp_automatic_replies_enabled:
            return "automatic_replies_disabled"
        if not self.config.whatsapp_live_outgoing_delivery_enabled:
            return "live_delivery_disabled"
        if self.config.whatsapp_outgoing_test_mode:
            return "test_mode_enabled"
        if self.config.whatsapp_runtime_environment != "live":
            return "live_environment_not_selected"
        if not self.config.whatsapp_live_delivery_operator_confirmed:
            return "live_delivery_not_operator_confirmed"
        if not self.config.mongodb_uri:
            return "live_database_not_configured"
        if (
            not self.config.whatsapp_live_database_name
            or self.config.mongodb_db_name != self.config.whatsapp_live_database_name
        ):
            return "live_database_scope_mismatch"
        if message.business_account_id != self.config.whatsapp_business_account_id:
            return "business_scope_mismatch"
        if message.receiving_phone_number_id != self.config.whatsapp_phone_number_id:
            return "receiving_phone_scope_mismatch"
        if message.synthetic_source:
            return "synthetic_source"
        if not message.normalized_destination:
            return "recipient_phone_unavailable"
        if message.recipient_identity_kind == "business_scoped_user_id" and not message.normalized_destination:
            return "recipient_phone_unavailable"
        allowlist = {
            normalize_phone(item.strip()).removeprefix("+")
            for item in self.config.whatsapp_outgoing_recipient_allowlist.split(",")
            if item.strip()
        }
        if message.normalized_destination.removeprefix("+") not in allowlist:
            return "recipient_not_allowlisted"
        if not self.config.live_outgoing_configuration_ready():
            return "live_configuration_incomplete"
        if await self.preferences.is_opted_out(
            message.business_account_id,
            message.receiving_phone_number_id,
            message.normalized_destination,
        ):
            return "recipient_opted_out"
        if message.source_type == "scheduled_notification":
            if message.message_type != "template" or not message.template_name:
                return "approved_template_unavailable"
            if self.identity_links is None:
                return "scheduled_provenance_unavailable"
            links = await self.identity_links.find_by_student_and_scope(
                message.expected_student_id or "", message.business_account_id,
                message.receiving_phone_number_id, active_only=True,
            )
            if not any(link.get("normalized_sender_phone_number")
                       and normalize_phone(link["normalized_sender_phone_number"]) == message.normalized_destination
                       for link in links):
                return "verified_identity_no_longer_active"
            if message.scheduled_reminder_id:
                if self.reminders is None:
                    return "scheduled_provenance_unavailable"
                reminder = await self.reminders.get(message.expected_student_id or "", message.scheduled_reminder_id)
                if not reminder or reminder.get("status") != "queued" or reminder.get("event_key") != message.source_event_id:
                    return "scheduled_provenance_mismatch"
                prefs = await self.reminders.get_preferences(message.expected_student_id or "")
                if not prefs or not prefs.get("opted_in") or reminder.get("reminder_type") not in prefs.get("reminder_types", []):
                    return "reminders_not_enabled"
                if self.scheduled_source_validator is None:
                    return "scheduled_source_validator_unavailable"
                if not await self.scheduled_source_validator(message.expected_student_id, message.scheduled_reminder_id):
                    return "scheduled_source_no_longer_current"
            else:
                if self.summaries is None or not message.scheduled_summary_id:
                    return "scheduled_summary_provenance_unavailable"
                summary = await self.summaries.get(message.expected_student_id or "", message.scheduled_summary_id)
                if not summary or summary.get("status") != "queued" or summary.get("summary_id") != message.source_event_id:
                    return "scheduled_summary_provenance_mismatch"
                prefs = await self.reminders.get_preferences(message.expected_student_id or "") if self.reminders is not None else None
                enabled_key = "daily_briefing_enabled" if summary.get("summary_type") == "daily_briefing" else "weekly_summary_enabled"
                if not prefs or not prefs.get(enabled_key):
                    return "academic_summary_preference_disabled"
                if not _inside_delivery_window(now, prefs):
                    return "outside_preferred_notification_hours"
                if self.scheduled_summary_validator is None:
                    return "scheduled_summary_validator_unavailable"
                if not await self.scheduled_summary_validator(message.expected_student_id, message.scheduled_summary_id):
                    return "academic_summary_no_longer_current"
            return None
        source = await self.incoming.get_by_message_id(
            message.receiving_phone_number_id, message.source_incoming_message_id
        )
        if source is None:
            return "source_message_unavailable"
        if not source.source_authenticated:
            return "source_not_authenticated"
        if source.synthetic_source:
            return "synthetic_source"
        if (
            source.business_account_id != message.business_account_id
            or source.receiving_phone_number_id != message.receiving_phone_number_id
            or not source.sender_phone_number
            or normalize_phone(source.sender_phone_number) != message.normalized_destination
            or source.original_message_timestamp != message.service_window_started_at
        ):
            return "source_provenance_mismatch"
        if message.service_window_started_at is None:
            return "service_window_timestamp_missing"
        elapsed = now - message.service_window_started_at
        if elapsed < timedelta(0) or elapsed >= timedelta(hours=24):
            return "service_window_expired"
        if message.requires_verified_identity:
            latest = await self.identification.identify(source)
            if (
                latest.linkage_status != "verified"
                or latest.matched_student_id != message.expected_student_id
            ):
                return "verified_identity_no_longer_active"
        return None


def _inside_delivery_window(now: datetime, preferences: dict) -> bool:
    try:
        zone = ZoneInfo(preferences.get("timezone", "Asia/Kolkata"))
        local = now.astimezone(zone).time()
        start = _clock_time(preferences.get("preferred_start"), local_time(8, 0))
        end = _clock_time(preferences.get("preferred_end"), local_time(20, 0))
        quiet_start = _clock_time(preferences.get("quiet_start"), None)
        quiet_end = _clock_time(preferences.get("quiet_end"), None)
    except (ValueError, TypeError):
        return False
    if not start <= local <= end:
        return False
    if quiet_start is not None and quiet_end is not None:
        if quiet_start <= quiet_end:
            if quiet_start <= local < quiet_end:
                return False
        elif local >= quiet_start or local < quiet_end:
            return False
    return True


def _clock_time(value, default):
    if value is None:
        return default
    if isinstance(value, local_time):
        return value
    if isinstance(value, str):
        return local_time.fromisoformat(value)
    raise TypeError("invalid stored notification clock time")
