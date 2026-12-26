"""Use the application's asyncio backend for AnyIO tests."""

import pytest


@pytest.fixture
def anyio_backend():
    return "asyncio"
