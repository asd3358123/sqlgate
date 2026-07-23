"""Read-channel abstraction: the read-only side of the impact pre-check.

A channel executes batched ``SELECT <idx> AS idx, COUNT(*) AS cnt ... UNION ALL``
queries against a read replica and returns ``{idx: count}``. It never writes.
Any failure to *measure* impact must surface as :class:`ReadChannelError` so the
pipeline treats a missing count as a hard stop, never fail-open.
"""
from abc import ABC, abstractmethod
from collections.abc import Iterator

# Each request bundles up to this many COUNT(*) statements with UNION ALL to keep
# the request count bounded on large batches.
BATCH_SIZE = 50


class ReadChannelError(RuntimeError):
    """The read channel could not measure impact (login/query failed, or a count
    could not be derived). The pipeline maps this to a hard stop, not a zero count.
    """


class ReadChannel(ABC):
    @abstractmethod
    def run_counts(self, db: str, indexed_sqls: list[str]) -> dict[int, int]:
        """Execute batched ``SELECT <idx> AS idx, COUNT(*) AS cnt ...`` UNION ALL
        queries and return ``{idx: count}``. Read-only. Raise
        :class:`ReadChannelError` on failure."""
        raise NotImplementedError


def union_all_batches(indexed_sqls: list[str], size: int = BATCH_SIZE) -> Iterator[str]:
    """Yield the indexed COUNT statements joined into ``UNION ALL`` chunks of ``size``."""
    for start in range(0, len(indexed_sqls), size):
        yield " UNION ALL ".join(indexed_sqls[start:start + size])
