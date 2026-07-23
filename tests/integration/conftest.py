"""Fixtures for the real-Postgres integration test.

The whole module is skipped unless ``SQLGATE_TEST_PG_DSN`` points at a throwaway
Postgres (see tests/integration/README.md). CI provides one via a service container;
locally, ``docker compose -f tests/integration/docker-compose.yml up -d`` then export the
DSN. These tests execute real SQL, so never point them at a database you care about.
"""
import os
from pathlib import Path

import pytest

DSN = os.environ.get("SQLGATE_TEST_PG_DSN")

# The module-level pytestmark in each integration test file applies the env skip; here we
# only need psycopg for the fixtures, and only when a DSN is actually set.
if DSN:
    psycopg = pytest.importorskip("psycopg")

POLICY_PATH = str(Path(__file__).parent / "integration_policy.yaml")


@pytest.fixture()
def policy():
    from sqlgate import config
    return config.load_policy(POLICY_PATH)


@pytest.fixture()
def pg_env(monkeypatch):
    """Point both the read channel and the write executor at the test DSN."""
    monkeypatch.setenv("SQLGATE_READ_DSN", DSN)
    monkeypatch.setenv("SQLGATE_WRITE_DSN", DSN)
    return DSN


@pytest.fixture()
def wallets(pg_env):
    """Create a fresh wallets table, seed it, and drop it on teardown.

    Yields a helper to read a user's credits over a SEPARATE connection, so a test
    reads committed state, not whatever the executor's own transaction saw.
    """
    with psycopg.connect(DSN) as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("DROP TABLE IF EXISTS wallets")
            cur.execute(
                "CREATE TABLE wallets (user_id int PRIMARY KEY, credits int NOT NULL DEFAULT 0)"
            )
            cur.execute("INSERT INTO wallets (user_id, credits) VALUES (42, 0), (43, 5)")

    def credits_of(user_id: int) -> int | None:
        with psycopg.connect(DSN) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT credits FROM wallets WHERE user_id = %s", (user_id,))
                row = cur.fetchone()
                return None if row is None else row[0]

    def row_count() -> int:
        with psycopg.connect(DSN) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM wallets")
                return cur.fetchone()[0]

    credits_of.row_count = row_count  # attach for convenience
    yield credits_of

    with psycopg.connect(DSN) as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("DROP TABLE IF EXISTS wallets")
