"""Pluggable executors (layer 4).

Only the dependency-free base types and the safe default (DryRunExecutor) are
imported eagerly. ArcheryExecutor (needs requests) and PostgresExecutor (needs
psycopg) are optional and imported lazily by ``sqlgate.executor.load_executor`` so
that importing this package never requires an optional dependency.
"""
from .base import ExecOutcome, Executor
from .dryrun import DryRunExecutor

__all__ = ["ExecOutcome", "Executor", "DryRunExecutor"]
