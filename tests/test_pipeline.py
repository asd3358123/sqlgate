"""Pipeline gate tests: the ordered chain that turns a rule verdict into a terminal
decision, driven against in-memory Executor / ReadChannel doubles.

The doubles record their calls and are fully configurable so each test isolates one
gate: the auto lane, the soft row-count blockers (0 rows / over auto / estimate
mismatch) that ``approved=True`` downgrades to warnings, the four HARD guards that
approval can NEVER lift, the ``execution_unknown`` mapping, and the fail-closed
executor/channel factory coupling.

The safety decision lives in ``pipeline.submit_sql`` — not in anything an LLM (or a
misconfigured backend) can say. These tests pin that behaviour.
"""
import re
from pathlib import Path

import pytest

from sqlgate import config, pipeline
from sqlgate.channels.base import ReadChannel, ReadChannelError
from sqlgate.executors.base import ExecOutcome, Executor

POLICY_PATH = Path(__file__).resolve().parent.parent / "policies" / "example.yaml"

# On-template samples (verified against the frozen example policy).
UPDATE_WALLET = "UPDATE wallets SET credits = credits + 100 WHERE user_id = 123"
UPDATE_TWO_WALLETS = (
    "UPDATE wallets SET credits = credits + 1 WHERE user_id = 1;"
    "UPDATE wallets SET credits = credits + 2 WHERE user_id = 2;"
)
# rejected: not an UPDATE/INSERT at the top level.
DELETE_STMT = "DELETE FROM accounts WHERE id = 1"


@pytest.fixture
def policy():
    return config.load_policy(POLICY_PATH)


# --------------------------------------------------------------------------- doubles

_IDX_RE = re.compile(r"^\s*SELECT\s+(\d+)\s+AS\s+idx", re.IGNORECASE)


class FakeExecutor(Executor):
    """In-memory Executor: records every dispatch, returns configured outcomes.

    ``dry`` is what ``dry_run`` returns (engine review + optional row estimate);
    ``done`` is what ``execute`` returns (terminal state, incl. ``unknown=True``).
    """

    def __init__(self, dry: ExecOutcome | None = None, done: ExecOutcome | None = None):
        self.dry = dry if dry is not None else ExecOutcome(
            ok=True, status="fake_review", ticket_id="T-1", estimated_rows=None
        )
        self.done = done if done is not None else ExecOutcome(
            ok=True, status="fake_done", ticket_id="T-1", estimated_rows=None
        )
        self.dry_calls: list[tuple[str, str, str]] = []
        self.exec_calls: list[tuple[str, str, str]] = []

    def dry_run(self, db: str, sql: str, title: str) -> ExecOutcome:
        self.dry_calls.append((db, sql, title))
        return self.dry

    def execute(self, db: str, sql: str, title: str) -> ExecOutcome:
        self.exec_calls.append((db, sql, title))
        return self.done


class FakeReadChannel(ReadChannel):
    """In-memory ReadChannel: returns a configurable COUNT per statement index.

    - ``count`` is the default returned for every index; ``per_idx`` overrides it.
    - ``drop`` omits those indexes from the result (simulates a degraded/partial read).
    - ``raise_error=True`` makes ``run_counts`` raise ``ReadChannelError`` (could not
      measure impact at all).
    """

    def __init__(
        self,
        count: int = 1,
        *,
        per_idx: dict[int, int] | None = None,
        drop: tuple[int, ...] = (),
        raise_error: bool = False,
    ):
        self.count = count
        self.per_idx = per_idx or {}
        self.drop = set(drop)
        self.raise_error = raise_error
        self.calls: list[tuple[str, list[str]]] = []

    def run_counts(self, db: str, indexed_sqls: list[str]) -> dict[int, int]:
        self.calls.append((db, list(indexed_sqls)))
        if self.raise_error:
            raise ReadChannelError("fake channel: forced measurement failure")
        out: dict[int, int] = {}
        for sql in indexed_sqls:
            m = _IDX_RE.match(sql)
            assert m, f"unexpected count SQL shape: {sql!r}"
            idx = int(m.group(1))
            if idx in self.drop:
                continue
            out[idx] = self.per_idx.get(idx, self.count)
        return out


# --------------------------------------------------------------------------- auto lane


def test_auto_path_end_to_end(policy):
    ex = FakeExecutor()
    ch = FakeReadChannel(count=1)  # within auto_max_rows (10)

    result = pipeline.submit_sql(
        policy, "main", UPDATE_WALLET, "reset", executor=ex, channel=ch
    )

    assert result["decision"] == "auto_executed"
    assert result["approved"] is False
    assert result["precheck"] == {1: 1}
    assert result["workflow_id"] == "T-1"
    assert result.get("warnings") is None
    # The write was actually dispatched exactly once.
    assert len(ex.exec_calls) == 1
    assert len(ch.calls) == 1


def test_over_auto_max_rows_precheck_parks(policy):
    ex = FakeExecutor()
    ch = FakeReadChannel(count=50)  # > auto_max_rows (10), <= approved_max_rows (1000)

    result = pipeline.submit_sql(
        policy, "main", UPDATE_WALLET, "reset", executor=ex, channel=ch
    )

    assert result["decision"] == "needs_human_review"
    assert any("50 rows > 10" in r for r in result["reasons"])
    # Parked before dispatch.
    assert ex.exec_calls == []


# ------------------------------------------- approved downgrades SOFT blockers only


def test_approved_downgrades_zero_rows(policy):
    ex = FakeExecutor()
    ch = FakeReadChannel(count=0)  # target absent / already applied -> soft

    result = pipeline.submit_sql(
        policy, "main", UPDATE_WALLET, "reset", approved=True, executor=ex, channel=ch
    )

    assert result["decision"] == "approved_executed"
    assert any("precheck 0 rows" in w for w in result["warnings"])
    assert len(ex.exec_calls) == 1


def test_approved_downgrades_over_auto_rows(policy):
    ex = FakeExecutor()
    ch = FakeReadChannel(count=50)  # > auto_max_rows -> soft when approved

    result = pipeline.submit_sql(
        policy, "main", UPDATE_WALLET, "reset", approved=True, executor=ex, channel=ch
    )

    assert result["decision"] == "approved_executed"
    assert any("50 rows > 10" in w for w in result["warnings"])
    assert len(ex.exec_calls) == 1


def test_approved_downgrades_estimate_mismatch(policy):
    # Engine estimate present for every statement (len(est) == len(stmts)) but the
    # measured COUNT disagrees -> soft blocker, downgraded when approved.
    ex = FakeExecutor(
        dry=ExecOutcome(
            ok=True, status="fake_review", ticket_id="T-1", estimated_rows={1: 5}
        )
    )
    ch = FakeReadChannel(count=3)  # != engine estimate 5, but within both ceilings

    result = pipeline.submit_sql(
        policy, "main", UPDATE_WALLET, "reset", approved=True, executor=ex, channel=ch
    )

    assert result["decision"] == "approved_executed"
    assert any("disagrees with engine estimate 5" in w for w in result["warnings"])
    assert len(ex.exec_calls) == 1


# ------------------------------------------- approved NEVER lifts the four HARD guards


def test_hard_guard_rejected_not_lifted_by_approval(policy):
    ex = FakeExecutor()
    ch = FakeReadChannel(count=1)

    result = pipeline.submit_sql(
        policy, "main", DELETE_STMT, "danger", approved=True, executor=ex, channel=ch
    )

    assert result["decision"] == "rejected"
    # No ticket is ever created for a rejected batch.
    assert ex.dry_calls == []
    assert ex.exec_calls == []


def test_hard_guard_precheck_read_error_not_lifted(policy):
    ex = FakeExecutor()
    ch = FakeReadChannel(raise_error=True)

    result = pipeline.submit_sql(
        policy, "main", UPDATE_WALLET, "reset", approved=True, executor=ex, channel=ch
    )

    assert result["decision"] == "needs_human_review"
    assert any("could not measure impact" in r for r in result["reasons"])
    assert ex.exec_calls == []


def test_hard_guard_missing_count_for_one_stmt_not_lifted(policy):
    ex = FakeExecutor()
    # Two UPDATEs, but the channel returns a count only for stmt 1.
    ch = FakeReadChannel(count=1, drop=(2,))

    result = pipeline.submit_sql(
        policy, "main", UPDATE_TWO_WALLETS, "reset", approved=True, executor=ex, channel=ch
    )

    assert result["decision"] == "needs_human_review"
    assert any("did not return the impact of stmt 2" in r for r in result["reasons"])
    assert ex.exec_calls == []


def test_hard_guard_count_over_approved_max_not_lifted(policy):
    ex = FakeExecutor()
    ch = FakeReadChannel(count=2000)  # > approved_max_rows (1000)

    result = pipeline.submit_sql(
        policy, "main", UPDATE_WALLET, "reset", approved=True, executor=ex, channel=ch
    )

    assert result["decision"] == "needs_human_review"
    assert any("absolute ceiling" in r for r in result["reasons"])
    assert ex.exec_calls == []


def test_hard_guard_insert_values_over_approved_max_not_lifted(policy):
    ex = FakeExecutor()
    ch = FakeReadChannel(count=1)
    # 1001 VALUES tuples: an off-template INSERT (approved would clear the park gate),
    # but the tuple count itself is the inserted-row count and exceeds the absolute
    # ceiling -> blocked even when approved.
    rows = ",".join(f"({i})" for i in range(1, 1002))
    sql = f"INSERT INTO accounts (user_id) VALUES {rows}"

    result = pipeline.submit_sql(
        policy, "main", sql, "bulk", approved=True, executor=ex, channel=ch
    )

    assert result["decision"] == "needs_human_review"
    assert any("absolute ceiling" in r for r in result["reasons"])
    assert ex.exec_calls == []


# ------------------------------------------------- executor outcome mapping


def test_execution_unknown_mapping(policy):
    ex = FakeExecutor(
        done=ExecOutcome(
            ok=False,
            status="dispatched",
            ticket_id="T-9",
            estimated_rows=None,
            unknown=True,
            error="dispatched but final state unconfirmed",
        )
    )
    ch = FakeReadChannel(count=1)

    result = pipeline.submit_sql(
        policy, "main", UPDATE_WALLET, "reset", executor=ex, channel=ch
    )

    assert result["decision"] == "execution_unknown"
    assert any("unconfirmed" in r for r in result["reasons"])
    # The write WAS dispatched — the whole point of execution_unknown.
    assert len(ex.exec_calls) == 1


def test_engine_error_dry_run_parks(policy):
    # dry_run reports the SQL itself is broken (engine review error): hard guard 2.
    # Even an approved bypass never runs broken SQL, and it is never dispatched.
    ex = FakeExecutor(
        dry=ExecOutcome(
            ok=False,
            status="engine_error",
            ticket_id="T-2",
            estimated_rows=None,
            error="syntax error near FROOM",
        )
    )
    ch = FakeReadChannel(count=1)

    result = pipeline.submit_sql(
        policy, "main", UPDATE_WALLET, "reset", approved=True, executor=ex, channel=ch
    )

    assert result["decision"] == "needs_human_review"
    assert any("reported an error" in r for r in result["reasons"])
    assert ex.exec_calls == []


def test_execute_not_ok_not_unknown_parks(policy):
    # The executor stopped BEFORE dispatch (audit could not pass / no approval):
    # a safe parked state, mapped to needs_human_review.
    ex = FakeExecutor(
        done=ExecOutcome(
            ok=False,
            status="parked",
            ticket_id="T-3",
            estimated_rows=None,
            error="audit not passed; ticket parked",
        )
    )
    ch = FakeReadChannel(count=1)

    result = pipeline.submit_sql(
        policy, "main", UPDATE_WALLET, "reset", executor=ex, channel=ch
    )

    assert result["decision"] == "needs_human_review"
    assert any("ticket parked" in r for r in result["reasons"])
    assert len(ex.exec_calls) == 1


# -------------------------------------------- factory safety coupling (fail-closed)


def test_real_executor_with_fake_channel_refuses(monkeypatch, policy):
    from sqlgate import executor as exmod

    monkeypatch.setenv("SQLGATE_READ_CHANNEL", "fake")
    # A real executor under a faked pre-check is fail-open; the factory must refuse.
    for real in ("postgres", "archery"):
        with pytest.raises(exmod.ConfigError, match="fail-open"):
            exmod.load_executor(real, policy)


def test_real_executor_with_unset_channel_refuses(monkeypatch, policy):
    from sqlgate import executor as exmod

    monkeypatch.delenv("SQLGATE_READ_CHANNEL", raising=False)  # unset -> defaults to fake
    with pytest.raises(exmod.ConfigError, match="fail-open"):
        exmod.load_executor("postgres", policy)


def test_dryrun_with_fake_channel_is_allowed(monkeypatch, policy):
    from sqlgate import executor as exmod
    from sqlgate.channels.fake import FakeChannel
    from sqlgate.executors.dryrun import DryRunExecutor

    monkeypatch.setenv("SQLGATE_READ_CHANNEL", "fake")
    # The harmless out-of-the-box default: dryrun + fake never touches a DB.
    assert isinstance(exmod.load_executor("dryrun", policy), DryRunExecutor)
    assert isinstance(exmod.load_channel("fake", policy), FakeChannel)
