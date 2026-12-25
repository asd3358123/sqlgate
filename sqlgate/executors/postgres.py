"""PostgresExecutor -- direct write via psycopg, no ticketing.

WARNING: this backend has **no external audit trail**. It commits straight to the
target database. For production, prefer a ticketed backend (e.g. ArcheryExecutor)
so every write leaves a reviewer, a rollback statement, and an execution log
outside the process that generated the SQL.

The whole batch runs in ONE transaction with a ``SET LOCAL statement_timeout`` so a
pathological statement cannot hold locks forever. Per-statement ``cur.rowcount`` is
captured into ``estimated_rows`` (1-based, aligned with rules.parse_statements so
the pipeline's indexes match).

Crash-safety: a failure *before* commit rolls the whole transaction back -> nothing
ran -> ``ok=False`` (safe to retry). A failure *during* commit is unconfirmed ->
``unknown=True`` (do NOT retry; verify manually first).
"""
import os

from .base import ExecOutcome, Executor

DEFAULT_TIMEOUT_MS = 30000


def _psycopg():
    try:
        import psycopg
    except ImportError as e:  # pragma: no cover - optional dep
        raise RuntimeError(
            "PostgresExecutor needs psycopg: run pip install -e '.[postgres]' in your sqlgate clone"
        ) from e
    return psycopg


class PostgresExecutor(Executor):
    def __init__(self, dsn: str | None = None, statement_timeout_ms: int | None = None):
        # Read lazily so constructing the executor never requires the env/dep to be
        # present; only actually running does.
        self._dsn = dsn
        self._timeout_ms = statement_timeout_ms

    def _connect_dsn(self) -> str:
        dsn = self._dsn or os.environ.get("SQLGATE_WRITE_DSN")
        if not dsn:
            raise RuntimeError("SQLGATE_WRITE_DSN is not set")
        return dsn

    def _timeout(self) -> int:
        if self._timeout_ms is not None:
            return self._timeout_ms
        return int(os.environ.get("SQLGATE_STATEMENT_TIMEOUT_MS", DEFAULT_TIMEOUT_MS))

    def _statements(self, sql: str) -> list[str]:
        # Reuse the same splitter the rules engine uses so estimated_rows indexes
        # line up with the pipeline's 1-based statement numbering.
        from ..rules import parse_statements

        return [s.sql(dialect="postgres") for s in parse_statements(sql)]

    def dry_run(self, db: str, sql: str, title: str) -> ExecOutcome:
        psycopg = _psycopg()
        stmts = self._statements(sql)
        estimated: dict[int, int] = {}
        conn = None
        try:
            conn = psycopg.connect(self._connect_dsn())
            conn.autocommit = False
            with conn.cursor() as cur:
                cur.execute(f"SET LOCAL statement_timeout = {self._timeout()}")
                for i, stmt in enumerate(stmts, 1):
                    cur.execute(stmt)
                    estimated[i] = cur.rowcount
            # Deliberately roll back: a dry run must not commit.
            conn.rollback()
            return ExecOutcome(ok=True, status="dry_run", ticket_id=None, estimated_rows=estimated)
        except Exception as e:  # noqa: BLE001 - nothing committed, safe to report failure
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
            return ExecOutcome(ok=False, status="dry_run_error", ticket_id=None,
                               estimated_rows=None, error=str(e))
        finally:
            if conn is not None:
                conn.close()

    def execute(self, db: str, sql: str, title: str) -> ExecOutcome:
        psycopg = _psycopg()
        stmts = self._statements(sql)
        estimated: dict[int, int] = {}
        conn = None
        try:
            conn = psycopg.connect(self._connect_dsn())
            conn.autocommit = False
            with conn.cursor() as cur:
                cur.execute(f"SET LOCAL statement_timeout = {self._timeout()}")
                for i, stmt in enumerate(stmts, 1):
                    cur.execute(stmt)
                    estimated[i] = cur.rowcount
        except Exception as e:  # noqa: BLE001 - failure BEFORE commit: transaction rolls back, nothing ran
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
                conn.close()
            return ExecOutcome(ok=False, status="error", ticket_id=None,
                               estimated_rows=None, error=str(e))

        # Everything queued; the only thing left is commit. From here the outcome
        # of a failure is UNCONFIRMED -- the commit may have landed. Never claim it
        # didn't run.
        try:
            conn.commit()
        except Exception as e:  # noqa: BLE001 - commit result unknown -> execution_unknown
            return ExecOutcome(ok=False, status="commit_unknown", ticket_id=None,
                               estimated_rows=estimated, unknown=True,
                               error=f"commit failed with unconfirmed state; verify manually, do not resubmit: {e}")
        finally:
            conn.close()
        return ExecOutcome(ok=True, status="committed", ticket_id=None, estimated_rows=estimated)
