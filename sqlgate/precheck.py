"""Impact pre-check: derive a read-only ``SELECT COUNT(*)`` from each UPDATE's
WHERE so the pipeline can measure how many rows the statement would actually touch
before deciding auto vs. human vs. block.

The count is the last row-count gate. If it can't be derived from the table+where
nodes alone, we raise rather than report an untrustworthy number.
"""
from .channels.base import ReadChannelError


def indexed_count_sql(idx: int, update_stmt) -> str:
    """One UPDATE -> ``SELECT <idx> AS idx, COUNT(*) AS cnt FROM <table> WHERE <where>``.

    The COUNT is rebuilt from the UPDATE's *table* and *where* nodes only. The measured
    number equals the rows the UPDATE actually touches ONLY when the statement has no
    other clause that changes the matched row set. ``rules.evaluate``'s arg whitelist
    already guarantees this (an UPDATE keeps only this/expressions/where); we re-verify
    it here because the pre-check is the final row-count gate — better to raise and abort
    than to silently measure the wrong row set while reporting "verified".
    """
    extra = sorted(
        k for k, v in update_stmt.args.items()
        if v and k not in {"this", "expressions", "where"}
    )
    if extra:
        raise ReadChannelError(
            f"stmt {idx}: unmodeled clause {','.join(extra)}; cannot derive a trustworthy COUNT"
        )
    table_sql = update_stmt.this.sql(dialect="postgres")
    where_sql = update_stmt.args["where"].this.sql(dialect="postgres")
    return f"SELECT {idx} AS idx, COUNT(*) AS cnt FROM {table_sql} WHERE {where_sql}"
