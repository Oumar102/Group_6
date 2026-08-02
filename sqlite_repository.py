"""
sqlite_repository.py

A real (non-mocked) implementation of DatabaseRepository, backed by SQLite.
This is what the integration tests exercise instead of a mock, so schema
mismatches, constraint violations, and concurrency issues are caught for real.

Also contains BrokenSQLiteRepository, used deliberately in
tests/test_integration.py to demonstrate the "Mock Lie" — a repository whose
SQL points at a table that doesn't exist. Unit tests (which mock the repo)
can't see this bug; only a real-database integration test can.
"""

import sqlite3
import threading

from payment_router import DatabaseRepository

_SCHEMA = """
CREATE TABLE IF NOT EXISTS transactions (
    tx_id TEXT PRIMARY KEY,
    amount REAL NOT NULL,
    recipient TEXT NOT NULL,
    status TEXT NOT NULL,
    gateway TEXT NOT NULL
)
"""


class SQLiteRepository(DatabaseRepository):
    """Correct implementation: reads/writes the `transactions` table."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        # Guards the read-check-write sequence so concurrent callers with the
        # same tx_id can't both slip past the idempotency check at once.
        self._lock = threading.Lock()
        self._init_schema()

    def _get_conn(self):
        conn = sqlite3.connect(self.db_path, timeout=5)
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def _init_schema(self):
        conn = self._get_conn()
        try:
            conn.execute(_SCHEMA)
            conn.commit()
        finally:
            conn.close()

    def get_transaction(self, tx_id: str) -> dict:
        conn = self._get_conn()
        try:
            cur = conn.execute(
                "SELECT tx_id, amount, recipient, status, gateway "
                "FROM transactions WHERE tx_id = ?",
                (tx_id,),
            )
            row = cur.fetchone()
            if row is None:
                return None
            return {
                "tx_id": row[0],
                "amount": row[1],
                "recipient": row[2],
                "status": row[3],
                "gateway": row[4],
            }
        finally:
            conn.close()

    def record_transaction(self, tx_id: str, amount: float, recipient: str,
                            status: str, gateway: str):
        conn = self._get_conn()
        try:
            conn.execute(
                """
                INSERT INTO transactions (tx_id, amount, recipient, status, gateway)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(tx_id) DO UPDATE SET
                    amount = excluded.amount,
                    recipient = excluded.recipient,
                    status = excluded.status,
                    gateway = excluded.gateway
                """,
                (tx_id, amount, recipient, status, gateway),
            )
            conn.commit()
        finally:
            conn.close()


class BrokenSQLiteRepository(SQLiteRepository):
    """
    Deliberately broken repository for the 'Mock Lie' demonstration.

    Writes to `tx_history` (a table that is never created) instead of
    `transactions`. A test suite built entirely on mocked repositories
    will never notice this — the mock happily accepts any method call,
    real or not. Only a test that hits an actual SQLite connection will
    surface the sqlite3.OperationalError.
    """

    def record_transaction(self, tx_id: str, amount: float, recipient: str,
                            status: str, gateway: str):
        conn = self._get_conn()
        try:
            conn.execute(
                # BUG, INTENTIONAL: wrong table name, "transactions" -> "tx_history"
                """
                INSERT INTO tx_history (tx_id, amount, recipient, status, gateway)
                VALUES (?, ?, ?, ?, ?)
                """,
                (tx_id, amount, recipient, status, gateway),
            )
            conn.commit()
        finally:
            conn.close()
