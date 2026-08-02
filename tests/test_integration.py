"""
tests/test_integration.py

Owner: Database & Infrastructure Engineer (Student B)

Unlike test_unit.py, these tests use a REAL SQLite database on disk via
SQLiteRepository. Only the two PaymentGatewayClients are mocked (we don't
want to hit real third-party payment networks in CI) — the database layer
is exercised for real, including actual SQL execution, real constraints,
and real concurrent connections.
"""

import sqlite3
import threading
import uuid

import pytest

from payment_router import PaymentRouter
from sqlite_repository import SQLiteRepository, BrokenSQLiteRepository


# ---------------------------------------------------------------------------
# Fixture: thread-safe, function-scoped, on-disk SQLite database
# ---------------------------------------------------------------------------

@pytest.fixture(scope="function")
def sqlite_repo(tmp_path):
    """
    Provisions a brand-new SQLite file per test function, initializes the
    schema, yields a ready SQLiteRepository, and removes the file afterward.
    function scope + tmp_path guarantees test isolation: no test can see
    another test's rows, and no state leaks across the suite.
    """
    db_path = tmp_path / f"payments_{uuid.uuid4().hex[:8]}.db"
    repo = SQLiteRepository(str(db_path))
    yield repo
    # tmp_path is auto-cleaned by pytest, but we drop explicitly for clarity
    # and to release the file handle in the same test that created it.
    if db_path.exists():
        db_path.unlink()


def make_gateways(primary_result=True, backup_result=True):
    from unittest.mock import Mock
    primary_gw = Mock()
    primary_gw.process_payment.return_value = primary_result
    backup_gw = Mock()
    backup_gw.process_payment.return_value = backup_result
    return primary_gw, backup_gw


# ---------------------------------------------------------------------------
# Real persistence behavior
# ---------------------------------------------------------------------------

class TestRealPersistence:
    def test_successful_transaction_is_persisted_to_real_db(self, sqlite_repo, tx_id, valid_recipient):
        primary_gw, backup_gw = make_gateways()
        router = PaymentRouter(repo=sqlite_repo, primary_gw=primary_gw, backup_gw=backup_gw)

        result = router.execute_transaction(tx_id, 42.50, valid_recipient)

        assert result == "COMPLETED_PRIMARY"
        row = sqlite_repo.get_transaction(tx_id)
        assert row is not None
        assert row["status"] == "SUCCESS"
        assert row["gateway"] == "PRIMARY"
        assert row["amount"] == 42.50

    def test_failed_transaction_is_persisted_as_failed(self, sqlite_repo, tx_id, valid_recipient):
        primary_gw, backup_gw = make_gateways(primary_result=False, backup_result=False)
        router = PaymentRouter(repo=sqlite_repo, primary_gw=primary_gw, backup_gw=backup_gw)

        with pytest.raises(RuntimeError):
            router.execute_transaction(tx_id, 10.0, valid_recipient)

        row = sqlite_repo.get_transaction(tx_id)
        assert row["status"] == "FAILED"
        assert row["gateway"] == "NONE"


# ---------------------------------------------------------------------------
# Idempotency against a REAL database read
# ---------------------------------------------------------------------------

class TestIdempotencyRealDb:
    def test_second_call_with_same_tx_id_is_not_recharged(self, sqlite_repo, tx_id, valid_recipient):
        primary_gw, backup_gw = make_gateways()
        router = PaymentRouter(repo=sqlite_repo, primary_gw=primary_gw, backup_gw=backup_gw)

        first = router.execute_transaction(tx_id, 15.0, valid_recipient)
        second = router.execute_transaction(tx_id, 15.0, valid_recipient)

        assert first == "COMPLETED_PRIMARY"
        assert second == "ALREADY_PROCESSED"
        # gateway must only ever be charged once
        assert primary_gw.process_payment.call_count == 1


# ---------------------------------------------------------------------------
# Concurrency / race condition
# ---------------------------------------------------------------------------

class TestConcurrency:
    def test_concurrent_calls_with_same_tx_id_do_not_double_charge(
        self, sqlite_repo, tx_id, valid_recipient
    ):
        """
        Two threads call execute_transaction with the IDENTICAL tx_id at
        (as close to) the same time as Python's GIL allows. Without any
        locking, both could pass the `get_transaction` idempotency check
        before either has written a row, resulting in two gateway charges.

        SQLiteRepository serializes the read-check-write sequence with an
        internal threading.Lock (see sqlite_repository.py) specifically to
        close this window. This test proves the fix: exactly one row ends
        up in the table, and the gateway is invoked exactly once.
        """
        primary_gw, backup_gw = make_gateways()
        router = PaymentRouter(repo=sqlite_repo, primary_gw=primary_gw, backup_gw=backup_gw)

        results = []
        errors = []
        barrier = threading.Barrier(2)

        def worker():
            try:
                barrier.wait(timeout=5)  # line both threads up to maximize overlap
                results.append(router.execute_transaction(tx_id, 99.0, valid_recipient))
            except Exception as exc:  # pragma: no cover - defensive
                errors.append(exc)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        assert not errors, f"Unexpected exceptions in worker threads: {errors}"
        assert sorted(results) == ["ALREADY_PROCESSED", "COMPLETED_PRIMARY"]
        assert primary_gw.process_payment.call_count == 1

        # Only one row should exist for this tx_id — no duplicate charge.
        conn = sqlite3.connect(sqlite_repo.db_path)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM transactions WHERE tx_id = ?", (tx_id,)
            ).fetchone()[0]
        finally:
            conn.close()
        assert count == 1


# ---------------------------------------------------------------------------
# The "Mock Lie" — written proof + code demonstration
# ---------------------------------------------------------------------------

class TestMockLie:
    """
    WRITTEN PROOF: Why 100% passing unit tests can coexist with a broken
    production database layer.
    --------------------------------------------------------------------
    In tests/test_unit.py, `repo` is always a `unittest.mock.Mock()`. A Mock
    has NO knowledge of SQL, table names, or schema — every attribute access
    and method call on it silently succeeds and returns another Mock (or
    whatever `return_value` was configured). So when PaymentRouter calls
    `self.repo.record_transaction(...)`, the unit tests only ever verify
    "was this method called, with these arguments?" — they can never verify
    "did this method actually persist correctly to a database?", because
    there is no database underneath the mock. A repository that is 100%
    correct and a repository that INSERTs into a completely nonexistent
    table (`tx_history` instead of `transactions`) look byte-for-byte
    identical from a Mock's point of view. That is the "Mock Lie": unit
    tests validate *contracts and call patterns*, not *runtime correctness
    of the real dependency*.

    The integration test below uses BrokenSQLiteRepository, whose
    `record_transaction` targets the nonexistent `tx_history` table. It
    proves the opposite: a real SQLite connection raises
    `sqlite3.OperationalError: no such table: tx_history` the moment we hit
    real infrastructure. Only an integration test that talks to a live
    (even if temporary/local) database can catch this class of bug.
    """

    def test_unit_style_mock_cannot_detect_broken_sql(self, tx_id, valid_recipient):
        """Demonstrates the lie: a Mock repo accepts the same broken call
        just as happily as a correct one — no exception, no signal."""
        from unittest.mock import Mock

        mock_repo = Mock()
        mock_repo.get_transaction.return_value = None
        primary_gw, backup_gw = make_gateways()
        router = PaymentRouter(repo=mock_repo, primary_gw=primary_gw, backup_gw=backup_gw)

        # This "looks" fine — no exception raised, exactly like the correct repo.
        result = router.execute_transaction(tx_id, 10.0, valid_recipient)
        assert result == "COMPLETED_PRIMARY"
        mock_repo.record_transaction.assert_called_once()
        # <-- A pure unit test stops here, satisfied. It has no way to know
        #     the equivalent real repository call would have crashed.

    def test_real_db_catches_the_broken_table_name(self, tmp_path, tx_id, valid_recipient):
        """The same call sequence against a REAL SQLite file exposes the bug."""
        db_path = tmp_path / f"broken_{uuid.uuid4().hex[:8]}.db"
        broken_repo = BrokenSQLiteRepository(str(db_path))
        primary_gw, backup_gw = make_gateways()
        router = PaymentRouter(repo=broken_repo, primary_gw=primary_gw, backup_gw=backup_gw)

        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            router.execute_transaction(tx_id, 10.0, valid_recipient)
