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



""" adding comments"""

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
    """
    Correct implementation: reads/writes the `transactions` table.

    Concurrency design
    -------------------
    PaymentRouter.execute_transaction() is NOT atomic on its own: it calls
    repo.get_transaction() (the idempotency check), then — outside of any
    database transaction — calls out to a payment gateway, and only
    afterwards calls repo.record_transaction() to persist the outcome. If
    two threads race with the same tx_id, both can pass the idempotency
    check before either has written a row, resulting in a double charge.
    Because payment_router.py is the fixed baseline under test, that
    critical section cannot be closed there — it has to be closed here, in
    the repository, using a lock keyed by tx_id:

    - get_transaction() acquires the tx_id's lock before reading.
      - If the record already exists with status SUCCESS, the caller
        (PaymentRouter) will short-circuit to ALREADY_PROCESSED and never
        call record_transaction() for this tx_id — so the lock is released
        immediately, right here, before returning.
      - Otherwise the lock is deliberately left HELD. The calling thread
        goes on to hit the gateway and will call record_transaction() next,
        which is the only other place that touches this lock.
    - record_transaction() releases the tx_id's lock after writing.

    A second thread calling get_transaction() with the same tx_id blocks
    until the first thread's full cycle (check -> charge -> write) is
    finished, so it always observes the freshly written SUCCESS row and
    correctly short-circuits instead of double-charging.
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._locks_guard = threading.Lock()   # protects the dict below
        self._tx_locks = {}                     # tx_id -> threading.Lock()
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

    def _lock_for(self, tx_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._tx_locks.get(tx_id)
            if lock is None:
                lock = threading.Lock()
                self._tx_locks[tx_id] = lock
            return lock

    def get_transaction(self, tx_id: str) -> dict:
        lock = self._lock_for(tx_id)
        lock.acquire()  # blocks here if another thread is mid-cycle for this tx_id

        conn = self._get_conn()
        try:
            cur = conn.execute(
                "SELECT tx_id, amount, recipient, status, gateway "
                "FROM transactions WHERE tx_id = ?",
                (tx_id,),
            )
            row = cur.fetchone()
        finally:
            conn.close()

        if row is None:
            result = None
        else:
            result = {
                "tx_id": row[0],
                "amount": row[1],
                "recipient": row[2],
                "status": row[3],
                "gateway": row[4],
            }

        if result and result.get("status") == "SUCCESS":
            # PaymentRouter will short-circuit to ALREADY_PROCESSED and
            # never call record_transaction() for this tx_id, so release now.
            lock.release()
        # else: keep the lock held; record_transaction() releases it.

        return result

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
            lock = self._lock_for(tx_id)
            if lock.locked():
                lock.release()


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