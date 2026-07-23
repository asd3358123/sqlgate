"""Read channels: the read-only impact pre-check side of sqlgate.

A channel runs batched ``SELECT COUNT(*)`` queries against a read replica and returns
``{idx: count}``. The concrete channels import their optional drivers lazily, so this
package imports cleanly without ``requests`` or ``psycopg`` installed.
"""
from .base import BATCH_SIZE, ReadChannel, ReadChannelError, union_all_batches
from .fake import FakeChannel
from .postgres import PostgresChannel
from .superset import SupersetChannel

__all__ = [
    "BATCH_SIZE",
    "ReadChannel",
    "ReadChannelError",
    "union_all_batches",
    "FakeChannel",
    "PostgresChannel",
    "SupersetChannel",
]
