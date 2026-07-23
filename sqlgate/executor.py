"""Executor / read-channel factories, plus the FROZEN safety coupling.

``load_executor`` and ``load_channel`` turn env-selected names into concrete
instances. They are the single enforcement point for the fail-closed startup rule:

    A REAL executor (anything other than ``dryrun``) combined with a non-real read
    channel (``fake``, unset, or missing) is a fail-OPEN configuration -- writes
    would auto-execute while the impact pre-check is faked. Refuse to start.

``dryrun`` + ``fake`` is the harmless out-of-the-box default; it lets the quickstart
demo show the full green path without touching any database.
"""
from __future__ import annotations

import os
from typing import TYPE_CHECKING

from .executors.base import Executor

if TYPE_CHECKING:  # avoid importing the channels/config packages at module load
    from .channels.base import ReadChannel
    from .config import Policy

DEFAULT_EXECUTOR = "dryrun"
DEFAULT_CHANNEL = "fake"

# A "real" executor writes to a real backend; a "real" channel measures real impact.
# Everything else (fake / unset / unknown) is non-real.
REAL_EXECUTORS = {"archery", "postgres"}
REAL_CHANNELS = {"superset", "postgres"}


class ConfigError(RuntimeError):
    """Raised at factory time for a fail-open or unknown configuration."""


def load_executor(name: str, policy: "Policy") -> Executor:
    name = (name or DEFAULT_EXECUTOR).strip().lower()

    # Safety coupling (FROZEN): a real executor demands a real read channel. The
    # channel is chosen by env, so we validate it here at construction time -- before
    # any SQL can be dispatched.
    if name in REAL_EXECUTORS:
        channel = (os.environ.get("SQLGATE_READ_CHANNEL") or DEFAULT_CHANNEL).strip().lower()
        if channel not in REAL_CHANNELS:
            raise ConfigError(
                f"refusing to start: real executor '{name}' with non-real read channel "
                f"'{channel}'. A faked impact pre-check under a real executor is fail-open. "
                f"Set SQLGATE_READ_CHANNEL to a real channel ({', '.join(sorted(REAL_CHANNELS))})."
            )

    if name == "dryrun":
        from .executors.dryrun import DryRunExecutor

        return DryRunExecutor()
    if name == "archery":
        from .executors.archery import ArcheryExecutor

        return ArcheryExecutor.from_env(policy)
    if name == "postgres":
        from .executors.postgres import PostgresExecutor

        return PostgresExecutor()
    raise ConfigError(f"unknown executor '{name}'")


def load_channel(name: str, policy: "Policy") -> "ReadChannel":
    name = (name or DEFAULT_CHANNEL).strip().lower()

    if name == "fake":
        from .channels.fake import FakeChannel

        return FakeChannel()
    if name == "superset":
        from .channels.superset import SupersetChannel

        return SupersetChannel()
    if name == "postgres":
        from .channels.postgres import PostgresChannel

        return PostgresChannel()
    raise ConfigError(f"unknown read channel '{name}'")
