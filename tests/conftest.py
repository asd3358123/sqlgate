"""Shared test fixtures. The whole suite runs against the frozen example policy."""
import sys
from pathlib import Path

import pytest

# Repo root = parent of tests/. Put it on sys.path so `import sqlgate` works when
# pytest is invoked from anywhere, and resolve the policy relative to it (not cwd).
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from sqlgate import config  # noqa: E402


@pytest.fixture(scope="session")
def policy():
    """The example policy every test targets. Session-scoped: parse it once."""
    return config.load_policy(REPO_ROOT / "policies" / "example.yaml")
