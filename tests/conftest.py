import os
import uuid

import pytest


@pytest.fixture(autouse=True)
def valid_api_key(monkeypatch):
    """
    Every test gets a valid, non-debug API key by default so tests that
    aren't specifically about the security guardrail don't have to think
    about it. Tests that DO test the guardrail override this explicitly
    with monkeypatch.delenv / monkeypatch.setenv inside the test body.
    """
    monkeypatch.setenv("PAYMENT_GATEWAY_API_KEY", "PROD_TEST_SECRET_KEY_123")
    yield


@pytest.fixture
def tx_id():
    """A fresh, unique transaction id per test to avoid cross-test collisions."""
    return f"tx_{uuid.uuid4().hex[:12]}"


@pytest.fixture
def valid_recipient():
    return "+15551234567"
