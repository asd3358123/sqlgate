"""End-to-end integration test against a real Postgres.

Unlike the unit tests (which use in-memory fakes), this drives the full pipeline through
``PostgresChannel`` (real ``SELECT COUNT(*)`` pre-check) and ``PostgresExecutor`` (real
transactional write), then verifies committed state over an independent connection. It is
the proof that the gate's decisions correspond to what actually happens in the database.
"""
import os

import pytest

from sqlgate import pipeline
from sqlgate.channels.postgres import PostgresChannel
from sqlgate.executors.postgres import PostgresExecutor

# Skip the whole module unless a throwaway Postgres DSN is provided. Module-level
# pytestmark (not a conftest one) is what actually applies the skip to these tests.
pytestmark = pytest.mark.skipif(
    not os.environ.get("SQLGATE_TEST_PG_DSN"),
    reason="SQLGATE_TEST_PG_DSN not set (real-Postgres integration test)",
)

MAIN = "main"


def _submit(policy, sql, *, approved=False):
    return pipeline.submit_sql(
        policy, MAIN, sql, "integration-test", approved=approved,
        executor=PostgresExecutor(), channel=PostgresChannel(),
    )


def test_auto_path_actually_commits(policy, wallets):
    """A template-matching credit auto-executes AND the row really changes."""
    res = _submit(policy, "UPDATE wallets SET credits = credits + 100 WHERE user_id = 42")
    assert res["decision"] == "auto_executed", res
    assert wallets(42) == 100  # read over a separate connection: the write committed


def test_rejected_never_runs(policy, wallets):
    """A dangerous statement is rejected and leaves the table untouched."""
    before = wallets.row_count()
    res = _submit(policy, "DELETE FROM wallets WHERE user_id = 42")
    assert res["decision"] == "rejected", res
    assert wallets.row_count() == before
    assert wallets(42) == 0  # unchanged


def test_precheck_reads_real_zero_count(policy, wallets):
    """The pre-check runs a real COUNT: a template match against a non-existent row
    measures 0 and parks (soft block), instead of blindly executing."""
    res = _submit(policy, "UPDATE wallets SET credits = credits + 100 WHERE user_id = 99999")
    assert res["decision"] == "needs_human_review", res
    assert any("0 rows" in r for r in res["reasons"]), res["reasons"]
    assert wallets(42) == 0 and wallets(43) == 5  # nothing moved


def test_tautology_rejected_no_write(policy, wallets):
    """A tautological WHERE would hit every row; it must be rejected, not committed."""
    res = _submit(policy, "UPDATE wallets SET credits = credits + 1 WHERE user_id = user_id")
    assert res["decision"] == "rejected", res
    assert wallets(42) == 0 and wallets(43) == 5


def test_off_template_parks_and_does_not_write(policy, wallets):
    """An off-template shape (raw literal set) parks for a human and writes nothing on
    the default lane."""
    res = _submit(policy, "UPDATE wallets SET credits = 999999 WHERE user_id = 42")
    assert res["decision"] == "needs_human_review", res
    assert wallets(42) == 0
