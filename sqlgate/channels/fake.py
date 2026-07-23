"""In-memory fake read channel. For demos and tests ONLY.

Returns a constant count for every requested index — it never touches a database.
Pairing a real executor with this channel is a fail-open configuration; the executor
factory refuses that combination (see ``sqlgate.executor``).
"""
import re

from .base import ReadChannel, ReadChannelError

_IDX_RE = re.compile(r"^\s*SELECT\s+(\d+)\s+AS\s+idx", re.IGNORECASE)


class FakeChannel(ReadChannel):
    """Return ``count`` as the impact of every statement. Demos and tests only."""

    def __init__(self, count: int = 1):
        self.count = count

    def run_counts(self, db: str, indexed_sqls: list[str]) -> dict[int, int]:
        # Read back the idx a real channel would SELECT so the mapping matches the
        # statement's true 1-based position (UPDATE-only; INSERTs get no count).
        counts: dict[int, int] = {}
        for sql in indexed_sqls:
            m = _IDX_RE.match(sql)
            if not m:
                raise ReadChannelError(f"FakeChannel: cannot read idx from {sql[:60]!r}")
            counts[int(m.group(1))] = self.count
        return counts
