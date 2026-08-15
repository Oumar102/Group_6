# Multi-Gateway Payment Router & Automated Quality Gate

Verification lab for `PaymentRouter`: a payment engine that validates input,
enforces idempotency, retries a primary gateway, falls back to a backup
gateway, and records every outcome to a database.

## Repository layout

```
payment_router.py          Core business engine under test (do not modify contract)
sqlite_repository.py       Real SQLite DatabaseRepository + BrokenSQLiteRepository (Mock Lie demo)
tests/
  conftest.py               Shared fixtures (valid API key, tx_id, valid_recipient)
  test_unit.py              Pure unit tests — mocked repo + mocked gateways
  test_integration.py       Real on-disk SQLite DB, concurrency test, Mock Lie proof
.github/workflows/ci.yml    3-stage GitHub Actions quality gate, matrix 3.10 / 3.11
pytest.ini                  Test discovery config
requirements.txt            pytest, pytest-cov
```

## Running locally

```bash
pip install -r requirements.txt
export PAYMENT_GATEWAY_API_KEY="LOCAL_DEV_KEY_NOT_DEBUG_MODE"

pytest tests/test_unit.py -v
pytest tests/test_integration.py -v
pytest --cov=payment_router --cov=sqlite_repository --cov-report=term-missing --cov-fail-under=90 tests/
```

Current status: **22/22 tests passing, 95% coverage** (gate requires ≥90%).

## Why unit tests and integration tests are both mandatory

`test_unit.py` mocks `DatabaseRepository` entirely, so it can assert *call
contracts* (was `record_transaction` called with the right arguments?) in
milliseconds, with no I/O. It cannot see whether those arguments would
actually survive a round-trip through real SQL.

`test_integration.py` runs against `SQLiteRepository`, a real on-disk
database, created and torn down per test via a function-scoped fixture. It
catches the class of bug a mock is structurally incapable of catching:
wrong table names, wrong column types, constraint violations, and race
conditions between concurrent connections.

### The "Mock Lie" — proven in `TestMockLie`

`BrokenSQLiteRepository.record_transaction` intentionally inserts into
`tx_history`, a table that is never created (the real schema only has
`transactions`). Two tests demonstrate the consequence:

- `test_unit_style_mock_cannot_detect_broken_sql` — swap in a plain
  `Mock()` in place of the broken repo and the call succeeds silently. A
  Mock has no schema; it can't tell a correct query from a broken one.
- `test_real_db_catches_the_broken_table_name` — the identical call
  sequence against `BrokenSQLiteRepository` raises
  `sqlite3.OperationalError: no such table: tx_history` immediately.

This is why 100% passing unit tests give **zero** guarantee that the
database layer actually works — only an integration suite against a real
database closes that gap.

## Concurrency test

`test_concurrent_calls_with_same_tx_id_do_not_double_charge` fires two
threads at `execute_transaction` with the same `tx_id` simultaneously
(synchronized with a `threading.Barrier` to maximize overlap). It asserts
the gateway is charged exactly once and exactly one row exists for that
`tx_id`. This is only meaningful against `SQLiteRepository`'s real
connection and internal lock — a mock has no shared state to race over.

## CI/CD pipeline

`.github/workflows/ci.yml` runs on every push/PR to `main`:

1. **Stage 1** — unit tests only (fast feedback, no I/O).
2. **Stage 2** — integration tests against real SQLite.
3. **Stage 3** — full suite with `--cov-fail-under=90`; the job fails and
   blocks the PR if coverage drops below 90%.

Matrix build runs both stages across Python 3.10 and 3.11 in parallel.

**Security note on secrets:** the spec's starter workflow included a
fallback of `${{ secrets.PAYMENT_GATEWAY_API_KEY || 'PROD_TEST_SECRET_KEY_123' }}`.
That fallback was removed here — hardcoding a usable key as a default
defeats the purpose of secret injection (anyone forking the repo or running
the workflow without the secret configured would get a working key for
free). The workflow now references `${{ secrets.PAYMENT_GATEWAY_API_KEY }}`
only; the repository secret must be configured for the pipeline to run at
all, which is the correct failure mode.

### Branch protection (must be configured in GitHub UI, not YAML)

Workflow files cannot enforce branch protection — it's a repository
setting. On GitHub: **Settings → Branches → Add branch ruleset** for `main`:

- Require a pull request before merging, ≥1 approval.
- Require status checks to pass before merging → select
  `quality-gate (3.10)` and `quality-gate (3.11)`.
- Do not allow bypassing the above settings.
- (Optional but recommended) Require branches to be up to date before merging.

### Adding the secret

**Settings → Secrets and variables → Actions → New repository secret**,
name `PAYMENT_GATEWAY_API_KEY`, value any string that is not
`DEBUG_MODE_KEY` (that value is explicitly blocked by the guardrail in
`payment_router.py`).

## Live demo playbook (10 minutes)

1. **Architecture & pipeline tour (2 min)** — walk the layout above; show
   how `test_unit.py` mocks both dependencies while `test_integration.py`
   swaps in `SQLiteRepository` via the `sqlite_repo` fixture, so the same
   `PaymentRouter` code is exercised two different ways.
2. **Live failure injection (3 min)** — instructor gives an unannounced
   chaos prompt. Create a feature branch, make the change (e.g. add a
   `504GatewayTimeout` exception path, bump `--cov-fail-under` to 95), open
   a PR.
3. **CI/CD execution (3 min)** — watch Actions run live; if a check goes
   red, read the log, push a fix commit, watch it turn green.
4. **Q&A defense (2 min)** — see below.

## Q&A prep: why can't unit tests alone catch SQL/schema errors?

Because a mocked repository is a stand-in with no real behavior behind
it — it records that a call happened and returns whatever was configured,
but it never parses SQL, never checks a table exists, and never enforces a
constraint. Correctness of the *interface contract* (mocked) and
correctness of the *runtime implementation against a real dependency*
(integration) are orthogonal properties; a full suite needs both, which is
exactly what this repo's two-stage pipeline enforces before it will let
code reach `main`.

## Demo Review
Pushed live for lecturer review on 2026-08-15.
