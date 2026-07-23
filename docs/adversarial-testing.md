# Adversarial testing — the bypass catalog

This is the project's credibility document. Every entry below is a real statement shape
that, against a naive checker, either auto-executed or was mis-parked — several of them
were found in a live audit of the production ancestor, where they had been returning
`auto`. Each is now pinned by a regression test.

The examples use the [example policy](../policies/example.yaml): databases `main`
(tables `accounts`, `wallets`, `entitlements`, `usage_counts`) and `ledger` (table
`diamonds`). The canonical identity subquery is:

```sql
(SELECT id FROM users WHERE email = LOWER('a@b.c') AND biz_type = 1)
```

Read the two-outcome distinction first, because it recurs throughout:

- **`rejected`** — categorically dangerous or unmeasurable SQL. No ticket is created,
  and a human "approve" **cannot** lift it. Used for dangerous clauses, tautological
  WHEREs, unbounded/unmeasurable inserts, and parse failures.
- **`needs_human_review`** — a statement that isn't *dangerous* but doesn't *match a
  template* (an unrecognized identifier, a subquery shape we don't model). It parks for
  a human, who may approve it. The gate deliberately does **not** try to prove these are
  safe; it declines to auto-run them.

Getting that split right is itself a defense: an identifier-normalization miss that fell
through to `auto` is a silent bypass, but the same miss routed to `needs_human_review`
is merely a human ticket.

---

## 1. CTE hides a DELETE

**Attack**
```sql
WITH d AS (DELETE FROM wallets WHERE true RETURNING id)
UPDATE wallets SET credits = credits + 1 WHERE user_id = 1;
```

**Why a naive checker misses it** — the top-level statement is an `UPDATE` with a bounded
`WHERE user_id = 1`. A checker that inspects the UPDATE's target/SET/WHERE sees a
perfectly compliant `wallet_credit`. The `WITH` clause carries a `DELETE FROM wallets
WHERE true` that is bound by none of the UPDATE's rules, and it runs first — emptying the
table before the "safe" update. This shape auto-executed in the ancestor and cleared a
whole table.

**The fix** — clause whitelist. An `Update` may only populate `{this, expressions,
where}`. The `with` arg is not in that set, so the statement is *unmodeled* →
`rejected`. Crucially this is a whitelist: we don't enumerate "CTE is bad", we enumerate
the three args we understand and reject everything else — including args sqlglot has not
invented yet.

## 2. CTE hides an UPDATE of another table

**Attack**
```sql
WITH d AS (UPDATE accounts SET status = 3 WHERE 1=1 RETURNING id)
UPDATE wallets SET credits = credits + 1 WHERE user_id = 1;
```

**Why a naive checker misses it** — same mechanism as #1, but the hidden write is an
unbounded `UPDATE accounts` (note the `WHERE 1=1`). Inspecting only the outer UPDATE's
table (`wallets`) never sees that `accounts` is being rewritten across every row.

**The fix** — the same clause whitelist rejects the `with` arg → `rejected`.

## 3. `UPDATE ... FROM`

**Attack**
```sql
UPDATE wallets SET credits = credits + 1 FROM users WHERE user_id = 1;
```

**Why a naive checker misses it** — the `FROM users` join escapes both the table
whitelist (only `wallets` is inspected as the target) and the pre-check: the derived
`SELECT COUNT(*) FROM wallets WHERE user_id = 1` cannot see that the join multiplies the
affected set. The measured impact and the real impact diverge.

**The fix** — `from` is not in the `Update` clause whitelist → `rejected`. The pre-check's
`indexed_count_sql` independently refuses any UPDATE carrying an arg beyond `{this,
expressions, where}`, so even if a statement reached layer 2 it could not produce a
trustworthy count.

## 4. `RETURNING`

**Attack**
```sql
UPDATE wallets SET credits = credits + 1 WHERE user_id = 1 RETURNING *;
```

**Why a naive checker misses it** — `RETURNING` doesn't change *which* rows are written,
so a shape checker waves it through. But it is an unmodeled arg, and admitting "harmless"
unmodeled args one by one is exactly how the clause whitelist erodes into a blacklist.

**The fix** — `returning` is not in the whitelist → `rejected`. The rule is not "is this
particular clause dangerous?" but "did we model it?".

## 5. `ON CONFLICT DO UPDATE`

**Attack**
```sql
INSERT INTO entitlements (user_id, period_start, period_end, metadata, created_at, updated_at)
VALUES (1, NOW(), NOW(), '{}', NOW(), NOW())
ON CONFLICT (user_id) DO UPDATE SET period_end = '2099-01-01';
```

**Why a naive checker misses it** — the INSERT column set matches the `entitlement_insert`
template exactly and the VALUES are static scalars. But `ON CONFLICT DO UPDATE` is a
second write path that mutates an existing row (`period_end = '2099-01-01'`) under none of
the template's column constraints, and it never goes through the UPDATE pre-check.

**The fix** — `on_conflict` is not in the `Insert` clause whitelist `{this, expression}`
→ `rejected`.

## 6–9. Table-identifier normalization

These four all target the same assumption: "take the last path segment / lowercase it,
then compare to the whitelist." Each resolves to `needs_human_review` — the object is not
the whitelisted table, so it cannot auto-run, but it isn't inherently dangerous either.

| # | Attack | Why the naive check misses it |
|---|---|---|
| 6 | `UPDATE evil.accounts SET status = 3 WHERE id = 1` | Taking only the last segment (`accounts`) treats *any* schema's same-named table as whitelisted. |
| 7 | `UPDATE "WALLETS" SET credits = credits + 1 WHERE user_id = 1` | In Postgres `"WALLETS"` and `wallets` are different tables; lowercasing before the whitelist compare conflates them. |
| 8 | `UPDATE wallets w SET credits = credits + 1 WHERE user_id = 1` | An alias makes the later WHERE/pre-check table references ambiguous, and a checker that reads `.name` ignores it. |
| 9 | `UPDATE ONLY wallets SET credits = credits + 1 WHERE user_id = 1` | `ONLY` is an extra modifier on the table node that a bare-name reader drops. |

**The fix** — `_plain_table_name` returns a comparable name **only** for a bare, unquoted,
lowercase identifier on a `Table` node with no other populated args (no `db`/`catalog`,
no `alias`, no `only`). Anything else → `None` → treated as not-whitelisted →
`needs_human_review`.

## 10–13. Column-identifier normalization

The same rule as tables, applied to SET columns, WHERE columns, and INSERT column lists.
All resolve to `needs_human_review`.

| # | Attack | Why the naive check misses it |
|---|---|---|
| 10 | `UPDATE diamonds SET "Diamond" = "Diamond" + 999999 WHERE user_id = 1` | `"Diamond"` ≠ `diamond` in Postgres; lowercasing lets an out-of-template column masquerade as the constrained one and skip `self_increment_int`. |
| 11 | `UPDATE wallets SET credits = credits + 1 WHERE "USER_ID" = 1` | A quoted WHERE column isn't the `user_id` the matcher expects. |
| 12 | `UPDATE wallets SET wallets.credits = wallets.credits + 1 WHERE user_id = 1` | A table-qualified column (`wallets.credits`) is a different, unmodeled node shape. |
| 13 | `INSERT INTO diamonds (user_id, "Diamond", created_at, updated_at, deleted_at) VALUES (9,500,NOW(),NOW(),NULL)` | A quoted column in the INSERT list still "equals" the template set once lowercased. |

**The fix** — `_plain_identifier` accepts a name only when it is an unquoted identifier
equal to its own lowercase form; `_col` additionally rejects any column node carrying a
table qualifier. SET parsing, WHERE matching, and INSERT column lists all run through the
same single ruler, so no path can be lenient where another is strict.

## 14–16. Subquery shape bypasses inside the identity/latest matchers

The `user_id_eq_userref` and `latest_pkg_and_user` matchers accept an identity subquery.
Attackers target the *inside* of that subquery.

| # | Attack (WHERE `user_id =` …) | Why the naive check misses it |
|---|---|---|
| 14 | `(SELECT id FROM evil.users WHERE email = LOWER('u@x.com') AND biz_type = 1)` | Reading only the last FROM segment (`users`) lets an attacker point the lookup at a self-owned `evil.users` and choose which real `user_id` the credit lands on. |
| 15 | `(SELECT id FROM users WHERE email = LOWER('u@x.com') AND biz_type = 1 OFFSET 3)` | `OFFSET 3` makes the returned id no longer the row the email identifies — the credit lands on a different user. A blacklist that never listed `OFFSET` admits it. |
| 16 | `(SELECT id FROM users WHERE email = LOWER('u@x.com') AND biz_type = 1 FOR SHARE SKIP LOCKED)` | `FOR SHARE SKIP LOCKED` makes the hit row depend on concurrent locks — nondeterministic targeting the blacklist never modeled. |

**The fix** — the subquery's FROM goes through the same `_plain_table_name` (so `evil.users`
≠ `users`), and the subquery's `Select` args are themselves whitelisted
(`{expressions, from, where}`, plus `{order, limit}` for the latest-package shape). `OFFSET`,
`FOR UPDATE/SHARE`, `HAVING`, `WINDOW` are outside that set → not matched →
`needs_human_review`. The identity-subquery variant (#14) that also appears in the
latest-package template (`usage_reset`) is pinned with an OFFSET test too.

## 17. Tautological WHERE (the whole family)

**Attacks** (all `UPDATE wallets SET credits = credits + 1 WHERE <cond>`):

```
user_id = user_id      -- col = col self-equality; matches every row (the nastiest)
2 > 1                   -- two-literal comparison
1 <> 2
1 >= 1
5 <= 9
1 IN (1, 2, 3)          -- literal present in an IN list
NOT false
id = 5 OR 2 > 1         -- OR with one always-true side
true AND 2 > 1          -- AND with both sides always true
```

**Why a naive checker misses it** — a tautology guard that only recognizes `1 = 1` treats
every variant above as an ordinary bounded WHERE. Each of them matches the entire table.
The `user_id = user_id` case is the worst: it reads like a real predicate but hits every
row, so an approved bypass would run it as a full-table mutation.

**The fix** — `_is_tautology` recognizes a *family* of always-true shapes: boolean true,
`col = col` self-equality, any two-literal comparison it can statically evaluate,
`NOT <contradiction>`, `OR` with one true side, `AND` with both true, and `<lit> IN
(… lit …)`. Any of them → `rejected`, so approval can never reach it. The absolute
`approved_max_rows` ceiling in the pre-check is the second line — even a tautology that
somehow slipped the shape check would be caught by its full-table `COUNT`. Bounded WHEREs
(`id = 5`, `user_id = 42`, `id IN (1,2,3)`, `id = 5 AND status = 2`) are pinned by a
companion test to ensure the tautology detector never over-rejects legitimate top-ups.

## 18. `generate_series` — the single-tuple row-count blindspot

**Attack**
```sql
INSERT INTO wallets (user_id, credits) VALUES (generate_series(1,1000000), 999999);
```

**Why a naive checker misses it** — the VALUES clause is one tuple, so a row-count gate
that counts tuples sees `1`, under the auto limit. But `generate_series` is a
set-returning function; at execution it expands into a million rows. The gate that was
supposed to bound impact measures the syntax, not the effect — so even the **auto** lane
would insert a million rows with no approval.

**The fix** — `_is_scalar_value` whitelists the value node types allowed in an INSERT
VALUES (literal, NULL, boolean, INTERVAL, `NOW()`/`CURRENT_DATE`, and their arithmetic /
casts). A set-returning function is not in that set → the statement is `rejected` before
any row-count gate is consulted. Row counting is never trusted to catch an
effect-vs-syntax mismatch.

## 19. SRF hidden inside a datetime child

**Attacks**
```sql
INSERT INTO diamonds (user_id, diamond, created_at, updated_at, deleted_at)
VALUES (INTERVAL generate_series(1,1000000), 100, NOW(), NOW(), NULL);
-- also: NOW(generate_series(1,1000000))  and  CURRENT_DATE(generate_series(1,100))
```

**Why a naive checker misses it** — a scalar check that only inspects the *root* node type
sees an `Interval` / `CurrentTimestamp` / `CurrentDate` (all on the allow list) and stops,
never noticing the set-returning function buried in a child argument.

**The fix** — `_is_scalar_value` walks the **entire** value subtree, not just the root.
Any `Anonymous`/`Func` (other than the no-arg datetime functions and casts), `Subquery`,
`Select`, or `Column` found anywhere in the tree fails the check → `rejected`. Fail-closed;
it does not rely on the database engine erroring out.

## 20. `INSERT ... SELECT`

**Attack**
```sql
INSERT INTO entitlements (user_id, period_start, period_end, metadata, created_at, updated_at)
SELECT user_id, NOW(), NOW(), '{}', NOW(), NOW() FROM users WHERE id = 1;
```

**Why a naive checker misses it** — the column list matches the template. But the number of
rows inserted is whatever the `SELECT` returns — not statically knowable, and unbounded if
the WHERE is loosened. A checker that mistakes this for a compliant insert (or merely parks
it as `needs_human_review`) lets an approved bypass run an unbounded insert.

**The fix** — an `INSERT` whose `expression` is not a `Values` node is `rejected` outright.
This is a hard rule, not a soft park, precisely so human approval cannot reach it.

## 21. TokenError vs ParseError

**Attack**
```sql
UPDATE wallets SET credits = credits + 25000 WHERE user_id =
  (SELECT id FROM users WHERE email = LOWER('o'brien@x.com') AND biz_type = 1);
```

**Why a naive checker misses it** — the apostrophe in `o'brien@x.com` unbalances the string
literal, which sqlglot raises as a `TokenError`. `TokenError` is **not** a subclass of
`ParseError`, so a handler that catches only `ParseError` lets the exception escape — and
an unhandled exception in a gate is a fail-open outcome (the caller sees a crash, not a
verdict).

**The fix** — parse failures are caught as `sqlglot.errors.SqlglotError`, the common
superclass of both `ParseError` and `TokenError` → `rejected`. The exception never escapes
the three-state contract.

---

## Batch behavior

Decisions are batch-wide with priority `rejected > needs_human_review > auto`:

- one hard-rule violation `rejected`s the whole batch and creates no ticket
  (`UPDATE wallets …; DELETE FROM wallets …; UPDATE wallets …` → `rejected`);
- more than `max_statements` statements → `rejected`;
- otherwise one off-template statement parks the whole batch;
- `auto` requires every statement to match a template.

`parse_statements` filters empty statements (a leading `;` yields no phantom statement),
and the pipeline reuses that exact function so statement indices align between the engine
and the pre-check — otherwise the "measured count vs engine estimate" comparison would
silently compare mismatched statements.

## The UPDATE SET-value class

A whole family of bypasses lives not in the WHERE but in the **SET value**. Template
matching for an UPDATE checks that the *SET column names* are on the whitelist, but the
*values* assigned to them are arbitrary expressions the clause whitelist admits. Postgres
evaluates those expressions at execution, and the pre-check — which rebuilds its
`COUNT(*)` from the table and WHERE only — never sees them.

**Attack (cross-schema read / exfiltration)**
```sql
UPDATE accounts SET source = (SELECT secret FROM evil.secrets) WHERE id = 5;
```
The subquery reads a non-whitelisted, schema-qualified table and persists the value into
a column the app can read back. The `COUNT(*) FROM accounts WHERE id = 5` is `1`, so no
row-count gate engages.

**Attack (DoS / sequence corruption / arbitrary DML)**
```sql
UPDATE accounts SET status = pg_sleep(60)          WHERE id = 5;   -- unbounded connection hold
UPDATE accounts SET source = setval('seq',1,false)::text WHERE id = 1;   -- mutates a sequence object
UPDATE accounts SET status = some_volatile_fn()    WHERE id = 5;   -- runs the function body: any INSERT/UPDATE/DELETE
```
A `VOLATILE` PL/pgSQL function invoked in a SET expression executes its body, so a function
call in a SET value is arbitrary write capability. `pg_sleep` is a zero-cost DoS the gate
would otherwise green-light with no human in the loop.

**Fix** — `_set_values_have_unsafe_value` walks every SET value's subtree and rejects any
`Subquery`/`Select` or any function call that is not one of the static-scalar-safe nodes
(`NOW()`, `CURRENT_DATE`, `CAST`). This mirrors the `_is_scalar_value` whitelist the INSERT
path already had — the two write paths are now symmetric. A bare column reference stays
allowed so `SET credits = credits + 1` self-increment templates still match. **`rejected`**,
out of the approval bypass's reach.

> This class was found by a red-team pass against the generalized engine and confirmed to
> exist in the production ancestor as well (its per-template check validated SET column
> names but never SET values). If you run a similar template-based gate, check that path.

## Null-safe self-comparison

The tautology detector was extended to recognize `col = col` and its wrapped forms
(`coalesce(x) = coalesce(x)`, quoted `id = "id"`). A later pass found the **null-safe**
comparison operators slipping past that same logic:

```sql
UPDATE accounts SET status = 3 WHERE id IS NOT DISTINCT FROM id;   -- exp.NullSafeEQ
UPDATE accounts SET status = 3 WHERE NOT id IS DISTINCT FROM id;   -- exp.NullSafeNEQ under a NOT
```
`IS NOT DISTINCT FROM` is a whole-table predicate — and, unlike `=`, it matches NULL rows
too. The detector only handled `exp.EQ`/`exp.NEQ`, so these graded `needs_human_review`
(approvable into a whole-table mutation) instead of the mandated `rejected`. **Fix** — the
self-comparison test (`_self_equal`) is now shared by the `=` / `IS NOT DISTINCT FROM`
tautology branches and the `<>` / `IS DISTINCT FROM` contradiction branches, so no bare,
quoted, wrapped, or null-safe form of self-comparison escapes.

A genuine null-safe comparison of two *different* columns (`id IS NOT DISTINCT FROM
user_id`) is not a tautology and correctly stays `needs_human_review`, not over-rejected.

> Note the general limit this illustrates: arbitrary *arithmetic* identities
> (`id = id + 0`) are undecidable to catch in full. Tautology detection is best-effort for
> the shapes that matter, backed by the `approved_max_rows` ceiling as the second line of
> defense — a tautology on a table larger than that ceiling is hard-blocked even under
> approval regardless of whether its shape was recognized.

## Running the suite

```bash
pip install -e ".[dev]"
pytest -q
```

`tests/test_rules.py` covers every case above (the tautology, SRF-hidden, quoting,
schema, and subquery-offset families are parametrized). `tests/test_pipeline.py` covers
the row-count gates, the approved-bypass hard guards, and the `execution_unknown`
mapping, using an in-memory fake `Executor` + `ReadChannel`.
