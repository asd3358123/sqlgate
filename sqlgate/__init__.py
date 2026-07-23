"""sqlgate — a deterministic, fail-closed write gate for LLM-generated SQL.

An LLM proposes UPDATE/INSERT statements; sqlgate decides — using a sqlglot AST
whitelist engine, a read-only impact pre-check, and a pluggable ticketed executor —
whether each statement may auto-execute, must go to a human, or is rejected outright.
The safety decision lives in code the model cannot influence: the model cannot talk
its way past the gate.

``load_env`` reads a ``.env`` in the current working directory if present, using
setdefault only — a value already set in the session environment always wins.
"""
import os
from pathlib import Path

__version__ = "0.1.0"


def load_env() -> None:
    """Load ``./.env`` (cwd) into ``os.environ`` if it exists; setdefault only, so
    session-level environment variables are never overridden."""
    env_path = Path(".env")
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
