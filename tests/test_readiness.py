import asyncio

import pytest

from app.config import Settings
from scripts.check_readiness import MONGO_TIMEOUT_MS, check_mongodb, configuration_checks, run


def test_readiness_configuration_only_does_not_expose_or_contact_providers():
    secret = "synthetic-secret-do-not-print"
    config = Settings(_env_file=None, whatsapp_access_token=secret, gemini_api_key=secret)
    lines = []

    class NeverClient:
        def __init__(self, *args, **kwargs):
            raise AssertionError("configuration-only readiness must not connect")

    rows = configuration_checks(config)
    assert any(row[0] == "WhatsApp credentials" and row[1] == "PARTIAL" for row in rows)
    assert asyncio.run(run(config=config, emit=lines.append, client_factory=NeverClient)) == 0
    assert secret not in "\n".join(lines)
    assert any("not contacted" in line for line in lines)


@pytest.mark.anyio
async def test_explicit_mongodb_readiness_uses_timeout_and_closes_client():
    config = Settings(_env_file=None, mongodb_uri="mongodb://synthetic.invalid")
    observed = {}

    class Admin:
        async def command(self, name):
            assert name == "ping"
            return {"ok": 1}

    class Client:
        admin = Admin()
        closed = False
        async def close(self):
            self.closed = True

    client = Client()

    def factory(uri, **kwargs):
        observed.update(uri=uri, **kwargs)
        return client

    status, detail = await check_mongodb(config, factory)
    assert status == "CONNECTED"
    assert "succeeded" in detail
    assert observed["serverSelectionTimeoutMS"] == MONGO_TIMEOUT_MS
    assert observed["connectTimeoutMS"] == MONGO_TIMEOUT_MS
    assert client.closed


@pytest.mark.anyio
async def test_mongodb_readiness_failure_reports_category_not_exception_message():
    config = Settings(_env_file=None, mongodb_uri="mongodb://synthetic.invalid")

    class Admin:
        async def command(self, name):
            raise RuntimeError("mongodb://username:password@host/private")

    class Client:
        admin = Admin()
        async def close(self):
            pass

    status, detail = await check_mongodb(config, lambda *args, **kwargs: Client())
    assert status == "FAILED"
    assert "RuntimeError" in detail
    assert "password" not in detail and "mongodb://" not in detail
