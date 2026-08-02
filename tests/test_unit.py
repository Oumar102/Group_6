"""
tests/test_unit.py

Owner: Lead Verification Architect (Student A)

Everything here is a PURE unit test: DatabaseRepository and
PaymentGatewayClient are both Mock objects, never a real database or a real
network call. That's the point — these tests are fast and isolated, but as
demonstrated in tests/test_integration.py, they are also blind to anything
that only breaks against a *real* dependency (wrong SQL, wrong table name,
schema drift, etc.).
"""

import time
from unittest.mock import Mock, patch

import pytest

from payment_router import PaymentRouter


def make_router(primary_result=True, backup_result=True):
    """Helper: build a PaymentRouter wired to fresh Mocks."""
    repo = Mock()
    repo.get_transaction.return_value = None
    primary_gw = Mock()
    primary_gw.process_payment.return_value = primary_result
    backup_gw = Mock()
    backup_gw.process_payment.return_value = backup_result
    router = PaymentRouter(repo=repo, primary_gw=primary_gw, backup_gw=backup_gw)
    return router, repo, primary_gw, backup_gw


# ---------------------------------------------------------------------------
# Security & environment variable handling
# ---------------------------------------------------------------------------

class TestSecurityGuardrail:
    def test_missing_api_key_raises_permission_error(self, monkeypatch, tx_id, valid_recipient):
        monkeypatch.delenv("PAYMENT_GATEWAY_API_KEY", raising=False)
        router, repo, primary_gw, backup_gw = make_router()
        # api_key is read in __init__, so build the router AFTER clearing the env
        router.api_key = None

        with pytest.raises(PermissionError, match="Unauthorized"):
            router.execute_transaction(tx_id, 10.0, valid_recipient)

        primary_gw.process_payment.assert_not_called()
        backup_gw.process_payment.assert_not_called()

    def test_debug_mode_key_raises_permission_error(self, monkeypatch, tx_id, valid_recipient):
        monkeypatch.setenv("PAYMENT_GATEWAY_API_KEY", "DEBUG_MODE_KEY")
        router, repo, primary_gw, backup_gw = make_router()
        router.api_key = "DEBUG_MODE_KEY"

        with pytest.raises(PermissionError, match="Unauthorized"):
            router.execute_transaction(tx_id, 10.0, valid_recipient)

        primary_gw.process_payment.assert_not_called()

    def test_valid_key_via_patch_dict_allows_execution(self, tx_id, valid_recipient):
        with patch.dict("os.environ", {"PAYMENT_GATEWAY_API_KEY": "REAL_PROD_KEY"}):
            router, repo, primary_gw, backup_gw = make_router()
            router.api_key = "REAL_PROD_KEY"
            result = router.execute_transaction(tx_id, 10.0, valid_recipient)

        assert result == "COMPLETED_PRIMARY"


# ---------------------------------------------------------------------------
# Input validation boundaries
# ---------------------------------------------------------------------------

class TestValidation:
    @pytest.mark.parametrize("amount", [0, -1, -0.01])
    def test_non_positive_amount_rejected(self, amount, tx_id, valid_recipient):
        router, *_ = make_router()
        with pytest.raises(ValueError, match="Invalid transaction amount"):
            router.execute_transaction(tx_id, amount, valid_recipient)

    @pytest.mark.parametrize("bad_recipient", [
        "5551234567",       # missing +
        "+0123456789",      # leading zero after +
        "not-a-number",
        "",
    ])
    def test_invalid_recipient_format_rejected(self, bad_recipient, tx_id):
        router, *_ = make_router()
        with pytest.raises(ValueError, match="Invalid E.164"):
            router.execute_transaction(tx_id, 10.0, bad_recipient)


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------

class TestIdempotency:
    def test_already_successful_transaction_short_circuits(self, tx_id, valid_recipient):
        router, repo, primary_gw, backup_gw = make_router()
        repo.get_transaction.return_value = {"tx_id": tx_id, "status": "SUCCESS"}

        result = router.execute_transaction(tx_id, 10.0, valid_recipient)

        assert result == "ALREADY_PROCESSED"
        primary_gw.process_payment.assert_not_called()
        backup_gw.process_payment.assert_not_called()
        repo.record_transaction.assert_not_called()

    def test_previously_failed_transaction_is_retried(self, tx_id, valid_recipient):
        router, repo, primary_gw, backup_gw = make_router()
        repo.get_transaction.return_value = {"tx_id": tx_id, "status": "FAILED"}

        result = router.execute_transaction(tx_id, 10.0, valid_recipient)

        assert result == "COMPLETED_PRIMARY"
        primary_gw.process_payment.assert_called_once()


# ---------------------------------------------------------------------------
# Retry logic against a flaky gateway
# ---------------------------------------------------------------------------

class TestRetryLogic:
    def test_primary_gateway_retried_after_transient_exception(self, tx_id, valid_recipient):
        repo = Mock()
        repo.get_transaction.return_value = None
        primary_gw = Mock()
        primary_gw.process_payment.side_effect = [TimeoutError("network timeout"), True]
        backup_gw = Mock()

        router = PaymentRouter(repo=repo, primary_gw=primary_gw, backup_gw=backup_gw)

        with patch("payment_router.time.sleep") as mock_sleep:
            result = router.execute_transaction(tx_id, 25.0, valid_recipient)

        assert result == "COMPLETED_PRIMARY"
        assert primary_gw.process_payment.call_count == 2
        mock_sleep.assert_called_once_with(0.1)
        backup_gw.process_payment.assert_not_called()
        repo.record_transaction.assert_called_once_with(
            tx_id, 25.0, valid_recipient, "SUCCESS", "PRIMARY"
        )

    def test_primary_exhausted_falls_back_to_backup(self, tx_id, valid_recipient):
        repo = Mock()
        repo.get_transaction.return_value = None
        primary_gw = Mock()
        primary_gw.process_payment.side_effect = ConnectionError("boom")
        backup_gw = Mock()
        backup_gw.process_payment.return_value = True

        router = PaymentRouter(repo=repo, primary_gw=primary_gw, backup_gw=backup_gw)

        with patch("payment_router.time.sleep"):
            result = router.execute_transaction(tx_id, 25.0, valid_recipient)

        assert result == "COMPLETED_BACKUP"
        assert primary_gw.process_payment.call_count == 2
        backup_gw.process_payment.assert_called_once()
        repo.record_transaction.assert_called_once_with(
            tx_id, 25.0, valid_recipient, "SUCCESS", "BACKUP"
        )


# ---------------------------------------------------------------------------
# Full circuit break — both gateways down
# ---------------------------------------------------------------------------

class TestCompleteFailure:
    def test_both_gateways_down_raises_and_logs_failed(self, tx_id, valid_recipient):
        repo = Mock()
        repo.get_transaction.return_value = None
        primary_gw = Mock()
        primary_gw.process_payment.side_effect = ConnectionError("HTTP 500")
        backup_gw = Mock()
        backup_gw.process_payment.side_effect = ConnectionError("HTTP 500")

        router = PaymentRouter(repo=repo, primary_gw=primary_gw, backup_gw=backup_gw)

        with patch("payment_router.time.sleep"):
            with pytest.raises(RuntimeError, match="Payment routing failed"):
                router.execute_transaction(tx_id, 25.0, valid_recipient)

        repo.record_transaction.assert_called_once_with(
            tx_id, 25.0, valid_recipient, "FAILED", "NONE"
        )

    def test_both_gateways_return_false_raises_and_logs_failed(self, tx_id, valid_recipient):
        """Gateways that decline (return False) rather than throw should also
        end in a logged FAILED state and a RuntimeError — not a silent no-op."""
        router, repo, primary_gw, backup_gw = make_router(
            primary_result=False, backup_result=False
        )

        with pytest.raises(RuntimeError, match="Payment routing failed"):
            router.execute_transaction(tx_id, 25.0, valid_recipient)

        repo.record_transaction.assert_called_once_with(
            tx_id, 25.0, valid_recipient, "FAILED", "NONE"
        )
