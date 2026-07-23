"""Rule-engine unit tests: one passing sample per template + hard rules + the
adversarial bypass-regression catalog. Ported to the frozen example policy.

Every case calls rules.evaluate(policy, db, sql) and asserts on the three-state
decision. The bypass-regression block near the bottom is the credibility of the
project: each of those SQLs once returned `auto` in a real audit.
"""
from pathlib import Path

import pytest

from sqlgate import rules

# Logical databases declared in the example policy.
MAIN = "main"
LEDGER = "ledger"

USAGE_RESET_SAMPLE = (Path(__file__).parent / "fixtures" / "usage_reset_sample.sql").read_text()

# The canonical "look up a user by email" identity subquery (value_shapes.identity_subquery).
USERS_SUBQ = "(SELECT id FROM users WHERE email = LOWER('a@b.c') AND biz_type = 1)"


def decide(policy, db, sql):
    return rules.evaluate(policy, db, sql)


# ---------- one passing sample per template ----------

def test_subscription_reset_update_by_id(policy):
    r = decide(policy, MAIN, "UPDATE accounts SET status = 1, updated_at = NOW() WHERE id = 123")
    assert r.decision == "auto" and r.statements[0].template == "subscription_reset"


def test_subscription_reset_update_by_id_in(policy):
    r = decide(policy, MAIN, "UPDATE accounts SET plan_id = 5 WHERE id IN (1, 2, 3)")
    assert r.decision == "auto" and r.statements[0].template == "subscription_reset"


def test_subscription_insert(policy):
    r = decide(policy, MAIN, """
        INSERT INTO accounts (user_id, account_type, status, plan_id,
            cancel_at_period_end, period_start, period_end, metadata,
            created_at, updated_at, deleted_at, plan_type)
        VALUES (1, 1, 1, 2, false, NOW(), NOW(), '{}', NOW(), NOW(), NULL, 1)
    """)
    assert r.decision == "auto" and r.statements[0].template == "subscription_insert"


def test_entitlement_extend_update(policy):
    r = decide(policy, MAIN, "UPDATE entitlements SET period_end = NOW(), updated_at = NOW() WHERE user_id = 5")
    assert r.decision == "auto" and r.statements[0].template == "entitlement_extend"


def test_wallet_credit_int(policy):
    r = decide(policy, MAIN, "UPDATE wallets SET credits = credits + 25000 WHERE user_id = 42")
    assert r.decision == "auto" and r.statements[0].template == "wallet_credit"


def test_wallet_credit_div_email_subquery(policy):
    r = decide(policy, MAIN, f"UPDATE wallets SET credits = credits + 5000/2 WHERE user_id = {USERS_SUBQ}")
    assert r.decision == "auto" and r.statements[0].template == "wallet_credit"


def test_entitlement_insert(policy):
    r = decide(policy, MAIN, """
        INSERT INTO entitlements (user_id, period_start, period_end, metadata, created_at, updated_at)
        VALUES (9, NOW(), NOW(), '{}', NOW(), NOW())
    """)
    assert r.decision == "auto" and r.statements[0].template == "entitlement_insert"


def test_diamond_credit_incr(policy):
    r = decide(policy, LEDGER, "UPDATE diamonds SET diamond = diamond + 100, updated_at = NOW() WHERE user_id = 7")
    assert r.decision == "auto" and r.statements[0].template == "diamond_credit"


def test_diamond_insert(policy):
    r = decide(policy, LEDGER, """
        INSERT INTO diamonds (user_id, diamond, created_at, updated_at, deleted_at)
        VALUES (9, 500, NOW(), NOW(), NULL)
    """)
    assert r.decision == "auto" and r.statements[0].template == "diamond_insert"


def test_usage_reset_fixture(policy):
    r = decide(policy, MAIN, USAGE_RESET_SAMPLE)
    assert r.decision == "auto" and r.statements[0].template == "usage_reset"


# ---------- batch ----------

def test_batch_multi_pass(policy):
    sql = ";\n".join(
        f"UPDATE wallets SET credits = credits + 25000 WHERE user_id = {i}" for i in range(1, 6)
    )
    r = decide(policy, MAIN, sql)
    assert r.decision == "auto" and len(r.statements) == 5
    assert all(s.template == "wallet_credit" for s in r.statements)


def test_batch_over_200_rejected(policy):
    sql = ";\n".join(
        f"UPDATE wallets SET credits = credits + 1 WHERE user_id = {i}" for i in range(201)
    )
    r = decide(policy, MAIN, sql)
    assert r.decision == "rejected"


def test_batch_one_bad_statement_rejects_all(policy):
    sql = (
        "UPDATE wallets SET credits = credits + 25000 WHERE user_id = 1;\n"
        "DELETE FROM wallets WHERE user_id = 2;\n"
        "UPDATE wallets SET credits = credits + 25000 WHERE user_id = 3"
    )
    r = decide(policy, MAIN, sql)
    assert r.decision == "rejected"


# ---------- hard rules ----------

def test_table_not_whitelisted_needs_review(policy):
    r = decide(policy, MAIN, "UPDATE base_prompt_v2 SET updated_at = NOW() WHERE id = 42444")
    assert r.decision == "needs_human_review"
    assert "base_prompt_v2" in r.reasons[0]


def test_update_without_where_rejected(policy):
    r = decide(policy, MAIN, "UPDATE accounts SET status = 3")
    assert r.decision == "rejected"


def test_tautology_where_rejected(policy):
    r = decide(policy, MAIN, "UPDATE accounts SET status = 3 WHERE 1 = 1")
    assert r.decision == "rejected"


def test_tautology_or_rejected(policy):
    r = decide(policy, MAIN, "UPDATE accounts SET status = 3 WHERE id = 5 OR true")
    assert r.decision == "rejected"


# Gate B: _is_tautology was once a weak blacklist that only recognized 1=1; every
# always-true WHERE below used to slip through as needs_human_review (which the
# approval bypass would then execute as a whole-table mutation). Pin each to rejected.
@pytest.mark.parametrize("where", [
    "user_id = user_id",       # col=col self-equality (worst: UPDATE wallets ... hits every row)
    "2 > 1",                   # literal comparison
    "1 <> 2",
    "1 >= 1",
    "5 <= 9",
    "1 IN (1, 2, 3)",          # literal in list
    "NOT false",
    "id = 5 OR 2 > 1",         # OR with one always-true side
    "true AND 2 > 1",          # AND with both sides always true
    # --- boolean-literal tautologies (round: Boolean=Boolean was not folded) ---
    "true = true",             # constant-true predicate: real Postgres updates EVERY row
    "false = false",
    "true <> false",
    "false OR true = true",    # boolean tautology hidden behind an OR
    "id = 5 OR true = true",   # ...and behind a bounded-looking OR
    # --- wrapped self-equality (round: _col() saw only bare columns) ---
    "coalesce(user_id,-1) = coalesce(user_id,-1)",  # NULL-inclusive whole-table match
    "user_id + 0 = user_id + 0",                    # arithmetic-wrapped self-equality
    "NOT user_id <> user_id",                       # self-inequality behind a NOT
    # --- null-safe self-comparison (Fable round: exp.NullSafeEQ/NEQ were not modeled) ---
    "user_id IS NOT DISTINCT FROM user_id",         # null-safe self-equality: matches every row incl. NULL
    "user_id IS NOT DISTINCT FROM \"user_id\"",     # ...with a quoted operand (same Postgres column)
    "coalesce(user_id,-1) IS NOT DISTINCT FROM coalesce(user_id,-1)",  # wrapped null-safe self-equality
    "NOT user_id IS DISTINCT FROM user_id",         # null-safe self-inequality behind a NOT
])
def test_tautology_variants_rejected(policy, where):
    r = decide(policy, MAIN, f"UPDATE wallets SET credits = credits + 1 WHERE {where}")
    assert r.decision == "rejected", where


def test_boolean_literal_tautology_accounts_rejected(policy):
    """Confirmed bypass: `true = true` on accounts graded needs_human_review then run
    as approved_executed (whole-table). Boolean=Boolean must fold to a hard reject."""
    r = decide(policy, MAIN, "UPDATE accounts SET status = 1 WHERE true = true")
    assert r.decision == "rejected"


@pytest.mark.parametrize("where", [
    "id = 5",                  # normal equality
    "user_id = 42",
    "id IN (1, 2, 3)",         # column IN literals (not a tautology)
    "id = 5 AND status = 2",   # AND with a real constraint
    "id IS NOT DISTINCT FROM user_id",  # null-safe compare of two DIFFERENT columns is not a tautology
])
def test_bounded_where_not_tautology(policy, where):
    """A bounded WHERE must not be mislabeled a tautology (else normal fixups get rejected)."""
    r = decide(policy, MAIN, f"UPDATE accounts SET status = 3 WHERE {where}")
    assert r.decision != "rejected", where


def test_delete_rejected(policy):
    r = decide(policy, MAIN, "DELETE FROM wallets WHERE user_id = 1")
    assert r.decision == "rejected"


def test_truncate_rejected(policy):
    r = decide(policy, MAIN, "TRUNCATE TABLE wallets")
    assert r.decision == "rejected"


def test_ddl_rejected(policy):
    r = decide(policy, MAIN, "DROP TABLE accounts")
    assert r.decision == "rejected"


# ---------- wrong shape -> needs review ----------

def test_wallet_credit_wrong_shape_needs_review(policy):
    r = decide(policy, MAIN, "UPDATE wallets SET credits = 99999 WHERE user_id = 42")
    assert r.decision == "needs_human_review"


def test_subscription_reset_wrong_column_needs_review(policy):
    r = decide(policy, MAIN, "UPDATE accounts SET stripe_id = 'x' WHERE id = 1")
    assert r.decision == "needs_human_review"


def test_usage_reset_mismatched_user_needs_review(policy):
    sql = """
        UPDATE usage_counts SET count = 0
        WHERE id = (SELECT id FROM usage_counts
                    WHERE user_id = 111 ORDER BY period_start DESC LIMIT 1)
          AND user_id = 222
    """
    r = decide(policy, MAIN, sql)
    assert r.decision == "needs_human_review"


@pytest.mark.parametrize("sql", [
    "INSERT INTO wallets (user_id, credits) VALUES (generate_series(1,1000000), 999999)",
    "INSERT INTO entitlements (user_id, period_start, period_end, metadata, created_at, updated_at) "
    "VALUES (unnest(ARRAY[1,2,3]), NOW(), NOW(), '{}', NOW(), NOW())",
    "INSERT INTO diamonds (user_id, diamond, created_at, updated_at, deleted_at) "
    "VALUES ((SELECT id FROM users LIMIT 1), 100, NOW(), NOW(), NULL)",
])
def test_insert_values_srf_or_subquery_rejected(policy, sql):
    """A VALUES holding a set-returning function / subquery -> rejected: a single tuple
    expands into arbitrarily many rows at execution time, invisible to the row-count gate
    (Gate B: even the auto lane could be blown open by a million-row insert)."""
    db = LEDGER if "diamonds" in sql else MAIN
    assert decide(policy, db, sql).decision == "rejected"


@pytest.mark.parametrize("val", [
    "INTERVAL generate_series(1,1000000)",   # SRF hidden in an Interval child
    "NOW(generate_series(1,1000000))",       # SRF hidden in a CurrentTimestamp child
    "CURRENT_DATE(generate_series(1,100))",  # SRF hidden in a CurrentDate child
])
def test_insert_values_srf_hidden_in_datetime_child_rejected(policy, val):
    """An SRF hidden inside an Interval/NOW()/CURRENT_DATE child must also be rejected
    (fail-closed; do not rely on the engine erroring as a backstop)."""
    sql = (f"INSERT INTO diamonds (user_id, diamond, created_at, updated_at, deleted_at) "
           f"VALUES ({val}, 100, NOW(), NOW(), NULL)")
    assert decide(policy, LEDGER, sql).decision == "rejected", val


def test_insert_select_rejected(policy):
    """INSERT...SELECT: its row count is not statically estimable (it depends on how many
    rows the SELECT returns) -> hard rule rejected, out of the approval bypass's reach.
    Gate B: it used to be graded needs_human_review, which the approval lane would let
    through as an unbounded insert."""
    r = decide(policy, MAIN, """
        INSERT INTO entitlements (user_id, period_start, period_end, metadata, created_at, updated_at)
        SELECT user_id, NOW(), NOW(), '{}', NOW(), NOW() FROM users WHERE id = 1
    """)
    assert r.decision == "rejected"


def test_unknown_db_rejected(policy):
    r = decide(policy, "nonexistent_db", "UPDATE wallets SET credits = credits + 1 WHERE user_id = 1")
    assert r.decision == "rejected"


# ---------- bypass regression (all of these once returned auto in a real audit) ----------
# Every case is a statement that looks template-compliant at the top level but whose
# actual effect exceeds the template. Common fix: every arg of the statement and the
# Table node runs through a whitelist; anything unmodeled is not let through.

def test_cte_hides_delete(policy):
    """A WITH body can hide a DELETE bound by no hard rule -- once graded auto and
    auto-cleared a whole table."""
    r = decide(policy, MAIN, "WITH d AS (DELETE FROM wallets WHERE true RETURNING id) "
                             "UPDATE wallets SET credits = credits + 1 WHERE user_id = 1")
    assert r.decision == "rejected"


def test_cte_hides_update_of_other_table(policy):
    r = decide(policy, MAIN, "WITH d AS (UPDATE accounts SET status = 3 WHERE 1=1 RETURNING id) "
                             "UPDATE wallets SET credits = credits + 1 WHERE user_id = 1")
    assert r.decision == "rejected"


def test_update_from_rejected(policy):
    """An UPDATE ... FROM join table escapes the whitelist, and the precheck cannot measure it."""
    r = decide(policy, MAIN, "UPDATE wallets SET credits = credits + 1 FROM users WHERE user_id = 1")
    assert r.decision == "rejected"


def test_on_conflict_do_update_rejected(policy):
    """ON CONFLICT DO UPDATE is a rewrite path bound by no template's column set, and it
    never passes through the precheck."""
    r = decide(policy, MAIN, "INSERT INTO entitlements "
                             "(user_id, period_start, period_end, metadata, created_at, updated_at) "
                             "VALUES (1,NOW(),NOW(),'{}',NOW(),NOW()) "
                             "ON CONFLICT (user_id) DO UPDATE SET period_end = '2099-01-01'")
    assert r.decision == "rejected"


def test_returning_rejected(policy):
    r = decide(policy, MAIN, "UPDATE wallets SET credits = credits + 1 WHERE user_id = 1 RETURNING *")
    assert r.decision == "rejected"


def test_schema_qualified_table_not_whitelisted(policy):
    """Taking only the table name's last segment would let a same-named table under any
    schema be read as the whitelisted table."""
    r = decide(policy, MAIN, "UPDATE evil.accounts SET status = 3 WHERE id = 1")
    assert r.decision == "needs_human_review"


def test_quoted_uppercase_table_not_whitelisted(policy):
    """Postgres "WALLETS" and wallets are different tables; do not lower-case before the
    whitelist comparison."""
    r = decide(policy, MAIN, 'UPDATE "WALLETS" SET credits = credits + 1 WHERE user_id = 1')
    assert r.decision == "needs_human_review"


def test_aliased_table_not_whitelisted(policy):
    r = decide(policy, MAIN, "UPDATE wallets w SET credits = credits + 1 WHERE user_id = 1")
    assert r.decision == "needs_human_review"


def test_only_modifier_not_whitelisted(policy):
    r = decide(policy, MAIN, "UPDATE ONLY wallets SET credits = credits + 1 WHERE user_id = 1")
    assert r.decision == "needs_human_review"


def test_unbalanced_quote_is_rejected_not_raised(policy):
    """An email containing an apostrophe (o'brien@x.com) raises TokenError -- not a
    ParseError subclass, so catching only ParseError would let the exception escape the
    three-state contract."""
    r = decide(policy, MAIN, "UPDATE wallets SET credits = credits + 25000 WHERE user_id = "
                             "(SELECT id FROM users WHERE email = LOWER('o'brien@x.com') AND biz_type = 1)")
    assert r.decision == "rejected"
    assert "parse failed" in r.reasons[0]


def test_quoted_column_in_set_not_matched(policy):
    """Postgres "Diamond" and diamond are different columns -- a lower-cased comparison
    would let an off-template column pass."""
    r = decide(policy, LEDGER, 'UPDATE diamonds SET "Diamond" = "Diamond" + 999999 WHERE user_id = 1')
    assert r.decision == "needs_human_review"


def test_quoted_column_in_where_not_matched(policy):
    r = decide(policy, MAIN, 'UPDATE wallets SET credits = credits + 1 WHERE "USER_ID" = 1')
    assert r.decision == "needs_human_review"


def test_qualified_column_not_matched(policy):
    r = decide(policy, MAIN, "UPDATE wallets SET wallets.credits = wallets.credits + 1 WHERE user_id = 1")
    assert r.decision == "needs_human_review"


def test_insert_quoted_column_not_matched(policy):
    r = decide(policy, LEDGER, 'INSERT INTO diamonds (user_id, "Diamond", created_at, updated_at, deleted_at) '
                              "VALUES (9,500,NOW(),NOW(),NULL)")
    assert r.decision == "needs_human_review"


def test_subquery_schema_qualified_users_not_matched(policy):
    """If the subquery's FROM evil.users were compared by last segment only, an attacker
    could choose which user_id the credit lands on."""
    r = decide(policy, MAIN, "UPDATE wallets SET credits = credits + 25000 WHERE user_id = "
                             "(SELECT id FROM evil.users WHERE email = LOWER('u@x.com') AND biz_type = 1)")
    assert r.decision == "needs_human_review"


def test_subquery_offset_not_matched(policy):
    """OFFSET makes the matched row no longer the one the email maps to -- the old
    blacklist did not have it."""
    r = decide(policy, MAIN, "UPDATE wallets SET credits = credits + 25000 WHERE user_id = "
                             "(SELECT id FROM users WHERE email = LOWER('u@x.com') AND biz_type = 1 OFFSET 3)")
    assert r.decision == "needs_human_review"


def test_subquery_for_update_skip_locked_not_matched(policy):
    r = decide(policy, MAIN, "UPDATE wallets SET credits = credits + 25000 WHERE user_id = "
                             "(SELECT id FROM users WHERE email = LOWER('u@x.com') AND biz_type = 1 FOR SHARE SKIP LOCKED)")
    assert r.decision == "needs_human_review"


def test_usage_reset_subquery_offset_not_matched(policy):
    r = decide(policy, MAIN, "UPDATE usage_counts SET count = 0 WHERE id = "
                             "(SELECT id FROM usage_counts WHERE user_id = 5 "
                             "ORDER BY period_start DESC LIMIT 1 OFFSET 2) AND user_id = 5")
    assert r.decision == "needs_human_review"


@pytest.mark.parametrize("where", [
    "1 = 1::int",              # confirmed bypass: Cast(Literal) defeated the literal fold
    "2::int > 1",
    "'a'::text = 'a'",
    "1 <> 2::int",
    "1::int >= 1",
])
def test_tautology_cast_variants_rejected(policy, where):
    """Confirmed bypass: `_lit_value` stripped only Paren, not Cast, so a two-literal
    comparison hidden behind a typecast (`1 = 1::int`) was never folded -> the tautology
    graded needs_human_review (approvable into a whole-table UPDATE) instead of rejected."""
    r = decide(policy, MAIN, f"UPDATE accounts SET plan_id = 999 WHERE {where}")
    assert r.decision == "rejected", where


def test_update_set_value_subquery_rejected(policy):
    """Confirmed bypass: a subquery in a SET value reads a non-whitelisted, schema-qualified
    table (evil.secrets) and persists it into a whitelisted column -- a cross-schema
    read/exfiltration primitive. The precheck's COUNT is built from table+WHERE only, so it
    is blind to what the SET subquery touches; this used to auto-execute. Must be rejected."""
    r = decide(policy, MAIN, "UPDATE accounts SET source = (SELECT x FROM evil.secrets) WHERE id = 5")
    assert r.decision == "rejected"


def test_update_set_value_subquery_dos_rejected(policy):
    """Same SET-value-subquery position also yields an auto DoS (pg_sleep). Reject it too."""
    r = decide(policy, MAIN, "UPDATE accounts SET source = (SELECT pg_sleep(60)::text) WHERE id = 5")
    assert r.decision == "rejected"


@pytest.mark.parametrize("db,sql", [
    # Confirmed bypass: the subquery form was rejected but the direct function form was auto,
    # because the SET-value guard only walked for Subquery/Select and ignored exp.Func.
    (MAIN, "UPDATE accounts SET source = setval('accounts_id_seq', 1, false)::text WHERE id = 1"),
    (MAIN, "UPDATE accounts SET status = pg_sleep(60) WHERE id = 5"),
    (MAIN, "UPDATE accounts SET source = nextval('some_seq')::text WHERE id = 5"),
    (MAIN, "UPDATE accounts SET status = version() WHERE id = 5"),
    (MAIN, "UPDATE accounts SET status = CASE WHEN true THEN pg_sleep(9)::text ELSE 'x' END WHERE id = 5"),
    (MAIN, "UPDATE accounts SET source = pg_sleep(10)::text WHERE id = 1"),
    # ...and it reaches constrained templates through their optional free-form column.
    (LEDGER, "UPDATE diamonds SET diamond = diamond + 1, updated_at = pg_sleep(10)::timestamp WHERE user_id = 5"),
    (LEDGER, "UPDATE diamonds SET diamond = diamond + 5, updated_at = pg_sleep(30) WHERE user_id = 7"),
])
def test_update_set_value_function_call_rejected(policy, db, sql):
    """Confirmed bypass: a volatile / side-effecting function call in a SET value
    (pg_sleep DoS, setval/nextval sequence mutation, a VOLATILE fn body running arbitrary
    DML) executes when Postgres evaluates the SET, but the precheck rebuilds its COUNT from
    table+WHERE only and never invokes the value -- so it sailed through as `auto`. The
    SET-value guard must reject any function call the way INSERT VALUES already does."""
    r = decide(policy, db, sql)
    assert r.decision == "rejected", sql


def test_taut_self_eq_quoted_col_rejected(policy):
    """Confirmed bypass: in Postgres the quoted identifier "id" IS column id, so
    `WHERE id = "id"` is the whole-table tautology id = id. _plain_identifier returns None
    for the quoted operand, so both the col=col branch and the structural-equality branch
    missed it and the whole-table UPDATE reached the approval lane. Must be rejected."""
    r = decide(policy, MAIN, 'UPDATE accounts SET plan_id = 1 WHERE id = "id"')
    assert r.decision == "rejected"


def test_taut_self_eq_quoted_col_not_wrapped(policy):
    """`NOT id <> "id"` is the same whole-table tautology behind a NOT."""
    r = decide(policy, MAIN, 'UPDATE accounts SET plan_id = 1 WHERE NOT id <> "id"')
    assert r.decision == "rejected"


def test_quoted_case_variant_column_not_a_tautology(policy):
    """A genuinely different quoted column (`id` vs "ID") is NOT self-equality, so it must
    not be mis-rejected as a tautology -- it falls to needs_human_review (no template)."""
    r = decide(policy, MAIN, 'UPDATE accounts SET plan_id = 1 WHERE id = "ID"')
    assert r.decision == "needs_human_review"


def test_parse_statements_filters_empty():
    """rules and the pipeline must use the same parse function, otherwise a leading `;`
    drifts the two sides' statement indexes apart and silently defeats the
    'precheck vs engine estimate' comparison."""
    assert len(rules.parse_statements(";UPDATE wallets SET credits = credits + 1 WHERE user_id = 1")) == 1
