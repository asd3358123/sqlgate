# Integration tests

These drive the **full pipeline against a real backend** — unlike the unit tests, which
use in-memory fakes. They prove the gate's decisions correspond to what actually happens
in the database: an `auto_executed` really commits, a `rejected` really never runs, and
the pre-check reads a real `COUNT(*)`.

Every test is skipped unless the backend's DSN is set, so a plain `pytest` stays green
without any database.

## Postgres (`test_postgres_integration.py`)

Real `PostgresChannel` (pre-check) + `PostgresExecutor` (transactional write) against a
throwaway Postgres. **Never point this at a database you care about** — it creates and
drops a `wallets` table and executes writes.

```bash
docker compose -f tests/integration/docker-compose.yml up -d
export SQLGATE_TEST_PG_DSN=postgresql://postgres:itpw@localhost:5455/postgres
pip install -e ".[dev,postgres]"
pytest tests/integration -v
docker compose -f tests/integration/docker-compose.yml down
```

CI runs this automatically against a Postgres service container (see `.github/workflows/ci.yml`).

## Archery / Superset

`ArcheryExecutor` and `SupersetChannel` talk to external services that can't be spun up
in a container here. To smoke-test them against your own instances, set the env vars from
[`.env.example`](../../.env.example) (`ARCHERY_URL`, `SUPERSET_BASE_URL`, credentials) and
drive `pipeline.submit_sql` with `load_executor("archery", ...)` / `load_channel("superset", ...)`
against a **staging** database. Do not run write tests against production.
