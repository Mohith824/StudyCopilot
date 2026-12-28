"""Report local configuration readiness without contacting WhatsApp or Gemini."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable
from pathlib import Path
import sys
from typing import Any

from pymongo import AsyncMongoClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

try:
    from app.config import Settings, settings
    SETTINGS_LOAD_ERROR: str | None = None
except Exception as exc:  # configuration validation can fail before settings exist
    Settings = Any  # type: ignore[misc,assignment]
    settings = None
    SETTINGS_LOAD_ERROR = type(exc).__name__

MONGO_TIMEOUT_MS = 15_000


def _present(value: str | None) -> bool:
    return value is not None and bool(value.strip())


def _secret_present(value: Any) -> bool:
    return value is not None and bool(value.get_secret_value().strip())


def configuration_checks(config: Settings) -> list[tuple[str, str, str]]:
    """Return safe (name, status, explanation) rows; never include values."""
    rows: list[tuple[str, str, str]] = []
    rows.append(("Application configuration", "READY" if _present(config.app_name) else "BLOCKED",
                 "application metadata is present" if _present(config.app_name) else "APP_NAME is empty"))
    rows.append(("MongoDB configuration", "CONFIGURED" if _present(config.mongodb_uri) else "NOT CONFIGURED",
                 "URI present; connectivity not checked" if _present(config.mongodb_uri)
                 else "database-backed features need MONGODB_URI"))

    wa_required = (
        config.whatsapp_access_token,
        config.whatsapp_phone_number_id,
        config.whatsapp_business_account_id,
        config.whatsapp_verify_token,
        config.whatsapp_app_secret,
        config.whatsapp_api_version,
    )
    wa_count = sum(_secret_present(v) if hasattr(v, "get_secret_value") else _present(v) for v in wa_required)
    wa_status = "NOT CONFIGURED" if wa_count == 0 else "CONFIGURED" if wa_count == len(wa_required) else "PARTIAL"
    rows.append(("WhatsApp credentials", wa_status,
                 f"{wa_count}/{len(wa_required)} required values present; Meta connectivity not checked"))

    templates = {
        "reminder": _present(config.reminder_template_name),
        "daily briefing": _present(config.daily_briefing_template_name),
        "weekly summary": _present(config.weekly_summary_template_name),
    }
    configured = sum(templates.values())
    template_status = "CONFIGURED" if configured == len(templates) else "PARTIAL" if configured else "NOT CONFIGURED"
    rows.append(("Notification templates", template_status,
                 f"{configured}/3 names present; Meta approval is not verified"))

    ai_ready = config.ai_configuration_ready()
    ai_status = "CONFIGURED" if ai_ready else "NOT CONFIGURED"
    gate_status = "ELIGIBILITY REVIEWED" if config.ai_api_client_age_eligible and config.ai_external_data_reviewed else "BLOCKED BY DEFAULT"
    rows.append(("AI provider configuration", ai_status,
                 f"provider settings only; no Gemini request made; external WhatsApp AI {gate_status.lower()}"))

    worker_values = (
        config.whatsapp_worker_poll_interval_seconds,
        config.whatsapp_worker_lease_seconds,
        config.whatsapp_worker_max_attempts,
        config.whatsapp_outgoing_worker_poll_interval_seconds,
        config.scheduler_poll_interval_seconds,
        config.scheduler_job_batch_size,
    )
    workers_ok = all(value > 0 for value in worker_values)
    rows.append(("Worker configuration", "READY" if workers_ok else "BLOCKED",
                 "validated intervals, leases, limits and batch size" if workers_ok else "invalid worker bounds"))

    feature_consistent = not (
        config.whatsapp_agent_external_ai_enabled
        and (not config.whatsapp_agent_enabled or config.ai_test_mode or not ai_ready
             or not config.ai_api_client_age_eligible or not config.ai_external_data_reviewed)
    )
    feature_detail = ("fail-closed defaults active" if not config.whatsapp_agent_enabled
                      else "agent integration enabled; verify each policy gate before use")
    rows.append(("Feature flag consistency", "READY" if feature_consistent else "BLOCKED", feature_detail))
    return rows


async def check_mongodb(config: Settings, client_factory: Callable[..., Any] = AsyncMongoClient) -> tuple[str, str]:
    if not _present(config.mongodb_uri):
        return "NOT CHECKED", "MONGODB_URI is not configured"
    client = None
    try:
        client = client_factory(config.mongodb_uri, serverSelectionTimeoutMS=MONGO_TIMEOUT_MS,
                                connectTimeoutMS=MONGO_TIMEOUT_MS, tz_aware=True)
        await client.admin.command("ping")
        return "CONNECTED", "MongoDB ping succeeded"
    except Exception as exc:  # safe category only; exception messages may contain connection details
        return "FAILED", f"MongoDB ping failed ({type(exc).__name__})"
    finally:
        if client is not None:
            await client.close()


async def run(*, config: Settings = settings, mongo: bool = False,
              client_factory: Callable[..., Any] = AsyncMongoClient,
              emit: Callable[[str], None] = print) -> int:
    emit("StudyPilot readiness (configuration is not proof of external connectivity)")
    if config is None:
        category = SETTINGS_LOAD_ERROR or "configuration_unavailable"
        emit(f"BLOCKED          | Settings validation: failed ({category}); no values were displayed")
        return 2
    for name, state, detail in configuration_checks(config):
        emit(f"{state:16} | {name}: {detail}")
    if mongo:
        state, detail = await check_mongodb(config, client_factory)
        emit(f"{state:16} | MongoDB connectivity: {detail}")
        if state == "FAILED":
            return 2
    else:
        emit("NOT CHECKED      | External connectivity: MongoDB, Meta and Gemini were not contacted")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--configuration-only", action="store_true",
                        help="explicitly select the default no-network configuration check")
    parser.add_argument("--check-mongodb", action="store_true", help="perform a read-only MongoDB ping")
    args = parser.parse_args()
    return asyncio.run(run(mongo=args.check_mongodb))


if __name__ == "__main__":
    raise SystemExit(main())
