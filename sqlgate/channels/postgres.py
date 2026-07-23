"""Direct PostgreSQL read channel.

Runs the derived COUNT(*) queries against a **read replica** in a single read-only
transaction. Point ``SQLGATE_READ_DSN`` at a replica / read-only role so the pre-check
can never write, even by accident.

``psycopg`` is an optional dependency (``pip install sqlgate[postgres]``) and is imported
lazily inside the method so the base package works without it.
"""
import os

from .base import ReadChannel, ReadChannelError, union_all_batches


class PostgresChannel(ReadChannel):
    """Read-only impact pre-check via psycopg against ``SQLGATE_READ_DSN``.

    The DSN targets one physical database (a read replica), so the logical ``db`` name
    is informational here — scope the DSN to the database you want counted.
    """

    def run_counts(self, db: str, indexed_sqls: list[str]) -> dict[int, int]:
        import psycopg

        dsn = os.environ.get("SQLGATE_READ_DSN")
        if not dsn:
            raise ReadChannelError("SQLGATE_READ_DSN is not set")

        counts: dict[int, int] = {}
        try:
            # One read-only transaction for the whole batch: the `with` block wraps a
            # single transaction, and read_only forbids any write at the server side.
            with psycopg.connect(dsn) as conn:
                conn.read_only = True
                with conn.cursor() as cur:
                    for batch_sql in union_all_batches(indexed_sqls):
                        cur.execute(batch_sql)
                        for idx, cnt in cur.fetchall():
                            counts[int(idx)] = int(cnt)
        except psycopg.Error as e:
            raise ReadChannelError(f"Postgres read channel failed: {e}") from e
        return counts
