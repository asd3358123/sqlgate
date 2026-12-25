"""DryRunExecutor -- the safe out-of-the-box default.

Executes nothing. Makes a fresh install followed by ``sqlgate submit`` harmless: the
auto lane is a no-op until a real executor is configured. The quickstart demo can
walk the full green path (rules -> precheck -> "execute") without ever touching a
database.
"""
import logging

from .base import ExecOutcome, Executor

log = logging.getLogger("sqlgate.executor")


class DryRunExecutor(Executor):
    def dry_run(self, db: str, sql: str, title: str) -> ExecOutcome:
        return ExecOutcome(ok=True, status="dry_run", ticket_id=None, estimated_rows=None)

    def execute(self, db: str, sql: str, title: str) -> ExecOutcome:
        # Log and return success WITHOUT touching any DB. This is what keeps the
        # default install safe: the "auto_executed" path is fully exercised yet
        # nothing is written.
        log.info("dry-run execute on db=%s title=%s (no database touched)", db, title)
        return ExecOutcome(ok=True, status="dry_run", ticket_id=None, estimated_rows=None)
