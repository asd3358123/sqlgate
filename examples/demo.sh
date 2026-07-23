#!/usr/bin/env bash
#
# demo.sh — drive sqlgate through its decision outcomes against the example policy,
# using the harmless out-of-the-box defaults (dryrun executor + fake read channel).
# NOTHING here touches a database: the dryrun executor writes nothing and the fake
# channel returns a constant impact of 1 row per statement.
#
#   ./examples/demo.sh
#
set -eu

# Run from the repo root so ./policies/example.yaml resolves.
cd "$(dirname "$0")/.."

export SQLGATE_POLICY="./policies/example.yaml"
export SQLGATE_EXECUTOR="dryrun"      # writes to no database
export SQLGATE_READ_CHANNEL="fake"    # constant count = 1, well under auto_max_rows

CLI="python -m sqlgate.cli"

hr() { printf '\n\033[1m== %s ==\033[0m\n' "$1"; }

# --- rejected ---------------------------------------------------------------
# A CTE hides a DELETE that no template constrains. The clause whitelist rejects
# the whole statement; no ticket is created and human approval cannot lift it.
hr "rejected — CTE-hidden DELETE (dangerous class, approval can't lift it)"
$CLI check --policy "$SQLGATE_POLICY" --db main \
  --sql "WITH d AS (DELETE FROM wallets WHERE true RETURNING id) UPDATE wallets SET credits = credits + 1 WHERE user_id = 1"

# --- needs_human_review -----------------------------------------------------
# Whitelisted table, but the SET is an absolute assignment, not credits = credits + <int>.
# It matches no template -> parked for a human.
hr "needs_human_review — off-template shape (absolute SET, not an increment)"
$CLI check --policy "$SQLGATE_POLICY" --db main \
  --sql "UPDATE wallets SET credits = 99999 WHERE user_id = 42"

# --- auto_executed ----------------------------------------------------------
# Matches wallet_credit; fake pre-check reports 1 row (<= auto_max_rows) -> the auto
# lane runs it through the dryrun executor (no DB touched).
hr "auto_executed — matches wallet_credit template, within row limits"
$CLI submit --policy "$SQLGATE_POLICY" --db main --title "demo-auto" \
  --sql "UPDATE wallets SET credits = credits + 100 WHERE user_id = 42"

# --- approved_executed ------------------------------------------------------
# The off-template statement from above, resubmitted with --approved. It passes every
# HARD guard (not a dangerous class; pre-check measured 1 row <= approved_max_rows), so
# the human-approved bypass executes. The off-template shape is downgraded to a warning.
hr "approved_executed — off-template but human-approved, hard guards all pass"
$CLI submit --approved --policy "$SQLGATE_POLICY" --db main --title "demo-approved" \
  --sql "UPDATE wallets SET credits = 99999 WHERE user_id = 42"

# --- rejected under --approved (hard guard) ---------------------------------
# Approval cannot rescue a rejected statement. A tautological WHERE stays rejected even
# with --approved: hard guards are categorical.
hr "rejected even with --approved — tautological WHERE is a hard guard"
$CLI submit --approved --policy "$SQLGATE_POLICY" --db main --title "demo-taut" \
  --sql "UPDATE wallets SET credits = credits + 1 WHERE user_id = user_id" || true

# --- execution_unknown (documented, not reproduced here) --------------------
# execution_unknown means a statement was dispatched but its final state is unconfirmed
# (executor timeout / partial commit). The dryrun executor always confirms success, so
# this outcome is NOT reproducible with the safe defaults — it only arises behind a real
# ticketed executor whose confirmation is lost. When you see it: confirm the ticket by
# hand and NEVER retry the batch. See docs/idempotency.md.
hr "execution_unknown — only reachable with a real executor (see docs/idempotency.md)"

printf '\nDone. Nothing was written to any database (dryrun + fake).\n'
