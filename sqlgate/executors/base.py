"""Executor abstraction (layer 4): pluggable ticketed execution.

An Executor turns a validated SQL batch into a real (or simulated) write. The
pipeline never touches a database directly; it hands the batch to an Executor and
interprets the returned ``ExecOutcome``. Two hard contracts live here:

- ``execute`` must be **crash-safe**: once the write is dispatched to the backend,
  any later error is reported as ``unknown=True`` and NEVER raised. A bare
  exception would leave the caller without a ticket id, tempting it to resubmit
  the same batch (double credit). See ``executors/archery.py`` for the full
  rationale ported from the production system.
- ``dry_run`` must not commit anything.
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class ExecOutcome:
    ok: bool                                # executed to a confirmed success
    status: str                             # backend-native terminal status string
    ticket_id: str | int | None             # audit handle if any
    estimated_rows: dict[int, int] | None   # engine's per-statement row estimate, 1-based, if backend provides
    unknown: bool = False                   # True -> dispatched but final state unconfirmed -> execution_unknown
    error: str | None = None


class Executor(ABC):
    @abstractmethod
    def dry_run(self, db: str, sql: str, title: str) -> ExecOutcome:
        """Validate/estimate without committing. estimated_rows if available; ok=True if it would run."""

    @abstractmethod
    def execute(self, db: str, sql: str, title: str) -> ExecOutcome:
        """Create ticket, pass audit, execute. Must be crash-safe: once dispatched, any later error
        returns ExecOutcome(unknown=True), never raises -- the pipeline maps that to execution_unknown."""

    # ---- optional capabilities -----------------------------------------------
    # Backends that lack an audit trail (e.g. direct psycopg) leave these unimplemented.
    # The server/CLI must catch NotImplementedError and answer
    # "not supported by executor '<name>'" instead of crashing.

    def get_status(self, ticket_id: str | int) -> dict:
        raise NotImplementedError

    def list_pending(self) -> dict:
        raise NotImplementedError
