"""Submit pipeline (layer 3): the ordered gate chain that turns a rule verdict
into a terminal decision, driven against the Executor / ReadChannel abstractions.

This is a generalized port of the production ``submit_sql``. The gate ORDER is the
product — do not reshuffle it:

    rejected (hard guard 1) -> dry_run/ticket -> engine-error (hard guard 2) ->
    row-count gates (engine estimate + INSERT VALUES length) ->
    precheck COUNT (missing -> stop = hard guard 3; > approved_max_rows -> hard
    guard 4; 0 rows / > auto_max_rows / estimate mismatch -> soft) ->
    execute + poll -> map terminal status to auto_executed / approved_executed /
    execution_unknown.

``approved=True`` (the human-authorized bypass) downgrades ONLY the SOFT blockers
into ``warnings`` and lets the batch execute. It can NEVER lift the four hard
guards: a categorically dangerous statement (``rejected``), SQL the engine reports
as broken, an impact the pre-check could not measure, or any statement whose
measured/declared impact exceeds ``approved_max_rows``. The safety decision lives
in this code, not in anything the model can say.
"""
from __future__ import annotations

from sqlglot import exp

from . import precheck, rules
from .channels.base import ReadChannel, ReadChannelError
from .config import Policy
from .executors.base import Executor


def check_sql(policy: Policy, db: str, sql: str) -> dict:
    """Run the rule engine only; create nothing, execute nothing."""
    r = rules.evaluate(policy, db, sql)
    return {
        "decision": r.decision,
        "reasons": r.reasons,
        "statements": [
            {"index": s.index, "template": s.template, "reason": s.reason}
            for s in r.statements
        ],
    }


def submit_sql(
    policy: Policy,
    db: str,
    sql: str,
    title: str,
    approved: bool = False,
    *,
    executor: Executor,
    channel: ReadChannel,
) -> dict:
    """Full pipeline.

    approved=False (default): only a batch that is entirely on-template (``auto``)
      AND clears the row-count + precheck gates auto-executes; everything else
      parks for a human or is rejected. This is the everyday backfill lane.
    approved=True (human-authorized bypass): an off-template
      ``needs_human_review`` batch (off-whitelist / wrong shape / over the auto row
      limit / precheck mismatch) is instead executed, and the reasons that would
      otherwise park it are downgraded to ``warnings``. Intended for the
      "measure impact, report to the user, get explicit authorization" workflow.
    """
    result = check_sql(policy, db, sql)
    result["approved"] = approved
    limits = policy.limits

    # Hard guard 1: a rejected batch (categorically dangerous SQL) never executes.
    # No ticket is created; approval cannot lift it.
    if result["decision"] == "rejected":
        return result

    # dry_run == create the ticket + read the engine review (row estimate). For the
    # default DryRunExecutor this touches nothing; for a real backend it submits a
    # never-executed workflow whose id we surface and whose execute() reuses.
    dry = executor.dry_run(db, sql, title)
    if dry.ticket_id is not None:
        result["workflow_id"] = dry.ticket_id
    result["workflow_status"] = dry.status

    # Off-template + not approved: park for a human to release in the backend UI.
    # (Checked before the engine-error guard, mirroring the reference order.)
    if result["decision"] == "needs_human_review" and not approved:
        return result

    warnings: list[str] = []  # approved mode: soft reasons that would otherwise park

    # Hard guard 2: the engine/executor reported the SQL itself is broken. Even an
    # approved bypass never runs syntactically/semantically broken SQL — that is not
    # an "impact size" question the human authorized. dry_run signals this with
    # ok=False (engine review error, or the ticket could not even be created).
    if not dry.ok:
        result["decision"] = "needs_human_review"
        result["reasons"].append(
            f"executor pre-check reported an error, parked (approval does not run "
            f"broken SQL): {dry.error}"
        )
        return result

    est = dry.estimated_rows or {}

    # Row-count gate (engine estimate, UPDATE side): a per-statement estimate over
    # auto_max_rows leaves the auto lane. Soft: approved downgrades it to a warning.
    over_est = sorted(i for i, n in est.items() if n > limits.auto_max_rows)
    if over_est:
        msg = (f"engine estimates > {limits.auto_max_rows} rows for stmt "
               + ",".join(map(str, over_est)))
        if not approved:
            result["decision"] = "needs_human_review"
            result["reasons"].append(msg)
            return result
        warnings.append(msg)

    # INSERT row-count gate: a VALUES form's tuple count IS its inserted-row count.
    # Symmetric with UPDATE — an absolute hard ceiling plus a soft auto ceiling.
    # parse_statements is the SAME function rules.evaluate used, so indexes line up.
    stmts = rules.parse_statements(sql)
    insert_rows = {
        i: len(s.expression.expressions)
        for i, s in enumerate(stmts, 1)
        if isinstance(s, exp.Insert) and isinstance(s.expression, exp.Values)
    }
    # Hard guard 4 (INSERT form): > approved_max_rows is blocked even when approved.
    hard_insert = sorted(i for i, n in insert_rows.items() if n > limits.approved_max_rows)
    if hard_insert:
        result["decision"] = "needs_human_review"
        result["reasons"].append(
            f"INSERT VALUES rows > {limits.approved_max_rows} (absolute ceiling, not "
            f"auto-executed even when approved): stmt " + ",".join(map(str, hard_insert))
        )
        return result
    over_insert = sorted(i for i, n in insert_rows.items() if n > limits.auto_max_rows)
    if over_insert:
        msg = (f"INSERT VALUES rows > {limits.auto_max_rows} for stmt "
               + ",".join(map(str, over_insert)))
        if not approved:
            result["decision"] = "needs_human_review"
            result["reasons"].append(msg)
            return result
        warnings.append(msg)

    # ---- precheck SELECT COUNT gate (UPDATE only) ----
    # Even the approved lane runs this — the COUNT is exactly the "how many rows"
    # figure shown to the user. If impact cannot be measured, we stop (hard guard 3):
    # never run SQL whose impact was not confirmed.
    updates = [(i, s) for i, s in enumerate(stmts, 1) if isinstance(s, exp.Update)]
    if updates:
        try:
            counts = channel.run_counts(
                db, [precheck.indexed_count_sql(i, s) for i, s in updates]
            )
        except ReadChannelError as e:
            result["decision"] = "needs_human_review"
            result["reasons"].append(
                f"precheck could not measure impact, parked (never run SQL whose "
                f"impact was not confirmed): {e}"
            )
            return result
        # Completeness (extends hard guard 3): every UPDATE must have a returned
        # COUNT. A missing one means impact went unmeasured (a degraded/partial read
        # response); falling back to 0 would silently skip the approved_max_rows
        # ceiling. Missing -> stop.
        missing = sorted(i for i, _ in updates if i not in counts)
        if missing:
            result["decision"] = "needs_human_review"
            result["reasons"].append(
                f"precheck did not return the impact of stmt "
                f"{','.join(map(str, missing))}, parked (never run SQL whose impact "
                f"was not measured)"
            )
            return result
        result["precheck"] = {i: counts[i] for i, _ in updates}
        # Compare against the engine estimate only when it lines up statement-for-
        # statement (a real backend provides one per stmt; DryRunExecutor provides none).
        est_comparable = len(est) == len(stmts)
        hard_blockers: list[str] = []
        soft_blockers: list[str] = []
        for i, _ in updates:
            cnt = counts[i]
            # Hard guard 4 (absolute row ceiling): a COUNT over approved_max_rows is
            # blocked in every mode. This catches the EFFECT, not the shape — a
            # tautological WHERE (e.g. user_id = user_id) that somehow slipped the
            # rule engine still hits the whole table here and is stopped; approval
            # cannot release it.
            if cnt > limits.approved_max_rows:
                hard_blockers.append(
                    f"stmt {i}: precheck {cnt} rows > {limits.approved_max_rows} "
                    f"(absolute ceiling, not auto-executed even when approved; "
                    f"suspected unbounded WHERE)"
                )
            elif cnt == 0:
                soft_blockers.append(f"stmt {i}: precheck 0 rows (target absent or already applied)")
            elif cnt > limits.auto_max_rows:
                soft_blockers.append(f"stmt {i}: precheck {cnt} rows > {limits.auto_max_rows}")
            elif est_comparable:
                e = est.get(i, 0)
                if e > 0 and cnt != e:
                    soft_blockers.append(
                        f"stmt {i}: precheck {cnt} rows disagrees with engine estimate {e}"
                    )
        if hard_blockers:
            result["decision"] = "needs_human_review"
            result["reasons"].extend(hard_blockers)
            return result
        if soft_blockers:
            if not approved:
                result["decision"] = "needs_human_review"
                result["reasons"].extend(soft_blockers)
                return result
            warnings.extend(soft_blockers)

    if warnings:
        result["warnings"] = warnings
        result["reasons"].append(
            "human-approved bypass (off-template); the following would park for "
            "review in non-approved mode: " + "; ".join(warnings)
        )

    # ---- all gates green: hand the batch to the executor (audit + execute + poll) ----
    outcome = executor.execute(db, sql, title)
    if outcome.ticket_id is not None:
        result["workflow_id"] = outcome.ticket_id
    result["workflow_status"] = outcome.status

    # Once the executor dispatched the write, an unconfirmed final state is
    # execution_unknown — NEVER a retryable failure. A multi-statement batch may have
    # partially committed; resubmitting would double-apply it. Force a human to verify.
    if outcome.unknown:
        result["decision"] = "execution_unknown"
        result["reasons"].append(
            outcome.error
            or "dispatched but final state unconfirmed; verify the ticket, do not resubmit"
        )
        return result
    if outcome.ok:
        # Distinguish the approved bypass from a template auto-run for the audit trail.
        result["decision"] = "approved_executed" if approved else "auto_executed"
        return result
    # Not ok and not unknown: the executor stopped BEFORE dispatch (engine error /
    # audit could not pass / did not reach approval). The ticket is parked — a safe state.
    result["decision"] = "needs_human_review"
    result["reasons"].append(
        outcome.error or "execution did not complete before dispatch; ticket parked"
    )
    return result
