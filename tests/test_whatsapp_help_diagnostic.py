from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.schemas.whatsapp import StoredWhatsAppIncomingMessage
from app.schemas.whatsapp_outgoing_message import WhatsAppOutgoingMessage
from scripts.diagnose_whatsapp_help import (
    DiagnosticPreflightError,
    _load_eligible_pair,
    _temporary_live_config,
    diagnose,
)


def isolated_disabled_live_config(**changes):
    values = {
        "_env_file": None,
        "mongodb_uri": "mongodb://synthetic.invalid",
        "mongodb_db_name": "studypilot_diagnostic_test",
        "whatsapp_live_database_name": "studypilot_diagnostic_test",
        "whatsapp_runtime_environment": "live",
        "whatsapp_outgoing_test_mode": False,
        "whatsapp_live_outgoing_delivery_enabled": False,
        "whatsapp_automatic_replies_enabled": False,
        "whatsapp_live_delivery_operator_confirmed": False,
        "whatsapp_access_token": "synthetic-test-token",
        "whatsapp_phone_number_id": "phone-id-test",
        "whatsapp_business_account_id": "business-test",
        "whatsapp_api_version": "v99.0",
        "whatsapp_outgoing_recipient_allowlist": "+15550000001",
    }
    values.update(changes)
    return Settings(**values)


def test_temporary_diagnostic_config_enables_one_process_copy_only():
    base = isolated_disabled_live_config()

    active = _temporary_live_config(base)

    assert active.whatsapp_live_outgoing_delivery_enabled is True
    assert active.whatsapp_automatic_replies_enabled is True
    assert active.whatsapp_live_delivery_operator_confirmed is True
    assert base.whatsapp_live_outgoing_delivery_enabled is False
    assert base.whatsapp_automatic_replies_enabled is False
    assert base.whatsapp_live_delivery_operator_confirmed is False


def test_diagnostic_rejects_test_mode_or_nonisolated_database():
    with pytest.raises(DiagnosticPreflightError, match="live-mode"):
        _temporary_live_config(isolated_disabled_live_config(
            whatsapp_runtime_environment="test", whatsapp_outgoing_test_mode=True,
        ))
    with pytest.raises(DiagnosticPreflightError, match="separately named"):
        _temporary_live_config(isolated_disabled_live_config(
            mongodb_db_name="studypilot_prod", whatsapp_live_database_name="studypilot_prod",
        ))


@pytest.mark.anyio
async def test_preflight_accepts_only_fresh_authenticated_allowlisted_help_source():
    now = datetime.now(timezone.utc)
    config = isolated_disabled_live_config()
    message = WhatsAppOutgoingMessage(
        source_incoming_message_id="wamid-source-diagnostic",
        business_account_id="business-test", receiving_phone_number_id="phone-id-test",
        recipient_identity_kind="phone_number", recipient_identity_key="+15550000001",
        normalized_destination="+15550000001", reply_content="Generic HELP reply",
        service_window_started_at=now,
        created_at=now,
        processing_status="pending", attempt_count=0,
    )
    source = StoredWhatsAppIncomingMessage(
        whatsapp_message_id="wamid-source-diagnostic", business_account_id="business-test",
        receiving_phone_number_id="phone-id-test", sender_phone_number="+15550000001",
        message_type="text", text_content="HELP", source_authenticated=True,
        original_message_timestamp=now, received_at=now,
    )

    class Outgoing:
        async def find_by_id(self, outgoing_id):
            assert outgoing_id == message.outgoing_message_id
            return message

    class Incoming:
        async def get_by_message_id(self, receiver, source_id):
            assert receiver == "phone-id-test"
            assert source_id == "wamid-source-diagnostic"
            return source

    assert await _load_eligible_pair(Outgoing(), Incoming(), message.outgoing_message_id, config, now) == message

    rejected_source = source.model_copy(update={"synthetic_source": True})

    class SyntheticIncoming(Incoming):
        async def get_by_message_id(self, receiver, source_id):
            return rejected_source

    with pytest.raises(DiagnosticPreflightError, match="authenticated production provenance"):
        await _load_eligible_pair(Outgoing(), SyntheticIncoming(), message.outgoing_message_id, config, now)


@pytest.mark.anyio
async def test_diagnostic_requires_cli_confirmation_before_database_access():
    lines = []
    result = await diagnose("synthetic-outgoing-id", config=isolated_disabled_live_config(), confirm=False)
    assert result == 2
