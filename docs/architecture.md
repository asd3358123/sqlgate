# Architecture

sqlgate turns "should this LLM-generated write run?" into a deterministic function of
the SQL's abstract syntax tree and a declarative policy — not a function of the model's
judgment. This document explains the five layers, the decision state machine, the one
design choice everything else hangs on (whitelist, not blacklist), and how to write
your own policy.

## Where sqlgate sits

sqlgate is **a tool in the agent's hand, not a proxy in front of the database.** It
intercepts the point where *the LLM decides which statement to run* — a tool call —
not the network traffic to the database.

```
[ LLM agent ] ──(proposes SQL)──▶ [ sqlgate MCP ] ──(only the compliant pass)──▶ [ executor ] ──▶ [ DB ]
```

This is deliberate. The verdict sqlgate computes is *semantic* — it matches a statement's
AST against declarative templates. That reasoning needs the parsed SQL, which is exactly
what a tool boundary has and a wire-protocol proxy does not (by the time bytes hit the
Postgres wire protocol they are compiled parameters, not a shape you can whitelist).

Three places a write gate could live, and why sqlgate is the first:

| form | intercepts | fits | cost |
|---|---|---|---|
| **A. MCP tool** *(this project)* | the agent's tool-call layer | an agent that composes its own SQL against business tables | requires the tool be the agent's **only** write path — the load-bearing assumption |
| B. DB proxy | the wire protocol | any client, not just an agent | must reimplement the PG wire protocol; still can't see the LLM's intent to whitelist it |
| C. in-app library | an application function call | your own backend code adding a gate | requires changing that code |

### The "sole write path" premise

Form A's guarantee holds **only when the MCP tool is the agent's single route to the
database.** If the same agent can also open a shell, holds a second set of DB
credentials, or can call another tool that writes, it can go around sqlgate — that is
not a gate bypass, it is a broken deployment assumption. Make the premise true by
**architecture, not convention**: the real database credentials live inside the
executor (e.g. `ArcheryExecutor`), the agent only ever holds a tool that passes through
the gate. An agent with no DB password and one gated tool has no other door. This
premise is stated as a first-class trust boundary in
[docs/threat-model.md](threat-model.md); honor it or the rest of this document does not
apply.

### Intended use: an internal write gate for agent-driven ops

The design center is **internal, first-party use** — a team letting an LLM run routine
database writes (backfills, compensations, one-off corrections) against its own
production tables, where the alternative today is a human hand-writing SQL or the agent
running with unfettered DB access. In that setting the whitelist maps cleanly onto "the
handful of write shapes ops actually performs," the ticketed executor supplies the audit
trail an enterprise already expects for production changes, and the sole-write-path
premise is enforceable because you control how the agent is deployed. It is **not**
positioned as a control over untrusted third parties or over SQL your application builds
from end-user input (see the threat model's out-of-scope list).

## The five layers

```
LLM SQL ─▶ (1) AST WHITELIST ENGINE ─▶ (2) IMPACT PRE-CHECK ─▶ (3) ROW-COUNT GATES
                fail-closed                read-only COUNT         auto vs approved
          ─▶ (4) TICKETED EXECUTOR ─▶ (5) IDEMPOTENCY (caller-side ledger)
                audit + rollback
```

### Layer 1 — AST whitelist engine (`rules.py` + `template.py`)

The batch is parsed with sqlglot (Postgres dialect) into a list of statements. Each
statement is subjected to **hard rules** and then **template matching**.

Hard rules are categorical and produce `rejected` (see the full list in
[docs/adversarial-testing.md](adversarial-testing.md)):

- only `UPDATE` / `INSERT` at the top level;
- statement count within `1..max_statements`;
- a per-statement-type **clause whitelist** — `Update: {this, expressions, where}`,
  `Insert: {this, expression}`. Any other populated arg (a CTE `with`, an
  `UPDATE...FROM`, `returning`, `on_conflict`, `order`, `limit`, …) is an *unmodeled
  clause* and rejects the statement;
- `UPDATE` must have a WHERE, and that WHERE must not be tautological;
- `INSERT` must be the `VALUES` form (not `INSERT...SELECT`), and every value must be a
  static scalar (no set-returning functions, subqueries, or column references anywhere
  in the value subtree);
- parse failures are caught as `SqlglotError` (a superclass of both `ParseError` and
  `TokenError`) and rejected — never allowed to escape.

Template matching then asks: does this statement match one of the declarative templates
in the policy for its `(database, table)`? A match yields the auto lane (`"auto"`); no
match parks the statement (`needs_human_review`). Templates are shape constraints —
which columns may be SET, what the WHERE must look like, which value matchers apply —
expressed in YAML and resolved against a fixed library of built-in matchers.

**Identifier normalization** runs through all of this: table names, SET/WHERE columns,
and INSERT column lists are only accepted as *bare lowercase* identifiers. A quoted
(`"WALLETS"`), schema-qualified (`evil.wallets`), aliased (`wallets w`), `ONLY`, or
table-qualified (`wallets.credits`) identifier is treated as **not** the whitelisted
object — it can never silently match a template.

The engine's output is a three-state `RuleResult` (`decision ∈ {auto,
needs_human_review, rejected}`), aggregated batch-wide with priority
`rejected > needs_human_review > auto`. One dangerous statement rejects the whole batch
and creates no ticket; one off-template statement parks the whole batch; `auto` requires
that *every* statement matched.

### Layer 2 — impact pre-check (`precheck.py` + `channels/`)

The engine tells you a statement *looks* compliant. Layer 2 measures what it will
actually touch. For each UPDATE, `indexed_count_sql` rebuilds
`SELECT <idx> AS idx, COUNT(*) AS cnt FROM <table> WHERE <where>` from the UPDATE's
**table and WHERE nodes only**. If the UPDATE has any arg beyond `{this, expressions,
where}`, the derivation refuses (it cannot produce a count you can trust) — this is the
same whitelist idea as layer 1, re-asserted at the last row-count gate.

The counts run over a `ReadChannel` — a read-only path to the database (or a replica).
Implementations: `SupersetChannel` (Superset SQL Lab), `PostgresChannel` (a read
replica via `psycopg`), and `FakeChannel` (a constant, for demos/tests only). Counts
are batched (`≤ 50` per `UNION ALL`) to bound the request count.

### Layer 3 — row-count gates (`pipeline.py`)

With a measured count per UPDATE (and the VALUES length per INSERT), the pipeline
applies the gates:

- `count > approved_max_rows` → **hard block** (even human approval cannot pass it);
- `count == 0`, or `count > auto_max_rows`, or a mismatch against the executor's own
  row estimate → **soft block** (parks; `approved=True` downgrades it to a warning);
- otherwise the auto lane proceeds.

A missing count (the channel returned nothing for a statement) is a **stop**, never a
silent zero — a degraded read response must not let the `approved_max_rows` ceiling be
skipped.

### Layer 4 — ticketed executor (`executor.py` + `executors/`)

Execution is pluggable behind the `Executor` ABC (`dry_run`, `execute`). Ships with:

- `DryRunExecutor` — the safe default; executes nothing, returns success, touches no DB;
- `ArcheryExecutor` — submits to Archery, walks the multi-level audit chain, executes,
  and polls to a terminal status, keeping a full audit + rollback trail;
- `PostgresExecutor` — direct `psycopg` execution in a transaction with a
  `SET LOCAL statement_timeout` (documented as having *no external audit trail* — prefer
  a ticketed backend in prod).

`execute` must be crash-safe: once a statement is dispatched, any later error returns
`ExecOutcome(unknown=True)` rather than raising, so the pipeline can map it to
`execution_unknown` instead of leaking an exception that hides the ticket id (which
would tempt a caller to re-send).

**Safety coupling (enforced at factory time):** a real executor (anything other than
`dryrun`) combined with a non-real read channel (`fake` / unset / missing) is a
fail-open configuration — writes would auto-execute while the impact pre-check is faked.
`load_executor` refuses that combination with a config error at startup. `dryrun` +
`fake` is the harmless out-of-the-box default.

### Layer 5 — idempotency (`ledger.py`)

The gate decides whether a *statement* runs. It does not, by itself, stop a caller from
re-fetching the same work item and crediting it twice. That's a caller-side concern, so
it lives in a small optional helper: a per-file JSON ledger of processed ids. See
[docs/idempotency.md](idempotency.md).

## Decision state machine

```
                        ┌───────────────────────── rejected  (terminal; approval cannot lift)
                        │
   parse + hard rules ──┤
                        │
                        └── (ok) ── template match ─┬── no  ── needs_human_review ─┐
                                                    │                              │ approved=True
                                                    │ yes                          │ + all hard guards pass
                                                    ▼                              ▼
                                            row-count + pre-check gates      row-count + pre-check gates
                                                    │                              │
                                     soft block ────┤                              ├──── hard guard hit ──▶ needs_human_review
                                                    │ pass                         │ pass
                                                    ▼                              ▼
                                              execute + poll                 execute + poll
                                                    │                              │
                                    finish ─────────┤              finish ─────────┤
                                                    ▼                              ▼
                                             auto_executed                 approved_executed
                                                    │                              │
                                    dispatched but ─┴──────────────────────────────┴──▶ execution_unknown
                                    not confirmed                                       (terminal; NEVER retry)
```

All five decisions are terminal. The engine's internal three states (`auto`,
`needs_human_review`, `rejected`) are **not** the final decisions: the pipeline promotes
`auto` to `auto_executed` only after the row-count and pre-check gates pass and the
executor confirms a terminal success. Keep that split in mind when reading the code —
`RuleResult.decision == "auto"` means "eligible for the auto lane", not "executed".

## Why whitelist, not blacklist

This is the load-bearing decision. A blacklist ("reject statements containing DELETE,
DROP, TRUNCATE, …; reject WHERE `1=1`") is a fail-**open** design: anything the author
did not think to forbid is allowed. That fails in three compounding ways.

1. **The library renames things underneath you.** sqlglot's AST arg keys change across
   versions — for example `from`/`with` became `from_`/`with_`. A blacklist keyed on
   "does the statement have a `with` arg?" silently stops matching the day the key
   changes, and a `WITH d AS (DELETE FROM wallets WHERE true RETURNING id) UPDATE …`
   sails through as `auto`. Nothing errors; the guard just evaporates.
2. **New syntax keeps arriving.** `ON CONFLICT DO UPDATE`, `FOR UPDATE SKIP LOCKED`,
   window frames — the surface you'd need to blacklist grows without bound, and every
   gap is a live bypass until someone notices.
3. **The dangerous shapes are unbounded but the safe ones are tiny.** For this problem
   the set of statements you actually want to auto-run is small and highly structured
   (a handful of templated UPDATEs/INSERTs on a handful of tables). It is far easier to
   enumerate that set completely than to enumerate everything outside it.

So sqlgate whitelists at every level:

- **clauses**: an `Update` may only populate `{this, expressions, where}`; an `Insert`
  only `{this, expression}`. Any other populated arg is *unmodeled* and rejected. This
  single rule is the CTE / `UPDATE...FROM` / `RETURNING` / `ON CONFLICT` defense — and
  it fails **closed** when sqlglot adds or renames an arg (the unknown key trips the
  rule) rather than open.
- **subquery args**: identity/latest subqueries whitelist their own Select args
  (`expressions`, `from`, `where`, and for the latest-package shape `order`/`limit`).
  `OFFSET`, `FOR UPDATE/SHARE SKIP LOCKED`, `HAVING`, `WINDOW` are not modeled → not
  matched → parked.
- **identifiers**: only bare lowercase names count as the whitelisted object.
- **INSERT values**: only a fixed set of static-scalar node types is allowed, checked
  over the entire value subtree.

The cost is that a legitimate-but-novel statement shape parks for a human until you add
a template for it. That is the intended tradeoff: a new safe shape is a one-line policy
edit; a missed dangerous shape is an incident.

## The template DSL

A policy is YAML validated into pydantic models (`load_policy` in `config.py`). The
top-level shape:

```yaml
version: 1
limits:
  max_statements: 200
  auto_max_rows: 10        # per-statement impact above this leaves the auto lane
  approved_max_rows: 1000  # absolute ceiling; even a human-approved bypass is blocked above this
databases:
  main:
    tables: [accounts, wallets, entitlements, usage_counts]
  ledger:
    tables: [diamonds]
value_shapes:              # optional; named reusable value shapes
  identity_subquery:       # (SELECT <id> FROM <table> WHERE <email> = LOWER('<str>') AND <k>=<int> ...)
    table: users
    id_column: id
    email_column: email
    extra_eq: { biz_type: 1 }
templates:
  - id: wallet_credit
    statement: update
    database: main
    table: wallets
    set:
      subset_of: [credits]
      constraints:
        credits: { matcher: self_increment_int }
    where: { matcher: user_id_eq_userref }
```

Rules of the schema:

- **`table`** must be whitelisted under at least one `databases` entry; `database`
  optionally restricts a template to one logical db. `load_policy` rejects a template
  whose table is not whitelisted, an unknown matcher name, duplicate template ids, and
  `auto_max_rows > approved_max_rows`.
- **UPDATE** templates need `set.subset_of` (the SET columns must be a *subset* of this
  list) and a `where` matcher. A column listed under `set.constraints` is **required** —
  it must be present in the SET clause **and** its value must satisfy the matcher.
  Columns in `subset_of` without a constraint are optional, free-value columns.
  (Consequence: a `wallet_credit`-style template that constrains `credits` will *not*
  match an update that touches only `updated_at` — the required column is absent.)
- **INSERT** templates need `columns.equals` — the INSERT column list must **equal**
  this set (order-insensitive). Values are validated as static scalars by the hard
  rules, so the template only pins the column set.

### Built-in matchers

Referenced by string name from the policy; validated against `template.MATCHERS`.

**WHERE matchers** — `(cond_ast, ctx) -> bool`:

| name | accepts |
|---|---|
| `id_eq_or_in_ints` | `id = <int>` or `id IN (<ints>)` |
| `id_or_user_id_eq_int` | `id = <int>` or `user_id = <int>` |
| `user_id_eq_int` | `user_id = <int>` |
| `user_id_eq_userref` | `user_id = <int \| identity_subquery>` |
| `latest_pkg_and_user` | `id = (SELECT id FROM <this table> WHERE user_id = <userref> ORDER BY period_start DESC LIMIT 1) AND user_id = <same userref>` |

**SET value matchers** — `(value_ast, ctx) -> bool`:

| name | accepts |
|---|---|
| `self_increment_int` | `<col> = <col> + <int>` or `<col> = <col> + <int>/<int>` |
| `literal_zero` | the integer literal `0` |

`MatchCtx` carries the resolved `Policy`, the current `db`/`table`, the SET column name
(for value matchers), and the resolved `IdentitySubquery` (or `None`). A matcher that
references the identity subquery when the policy defines none falls back to int-only —
it never crashes and never fails open.

Extend the library with `template.register_matcher(name, fn)`; `load_policy` will then
accept policies that reference your name.

## Where each concern lives

| concern | module |
|---|---|
| hard rules + template dispatch | `rules.py` |
| matcher library + `match_statement` | `template.py` |
| policy schema + validation | `config.py` |
| count derivation | `precheck.py` |
| read channels | `channels/` (`base`, `superset`, `postgres`, `fake`) |
| executors | `executors/` (`base`, `dryrun`, `archery`, `postgres`) |
| factories + safety coupling | `executor.py` |
| gate ordering + decisions | `pipeline.py` |
| MCP server / CLI | `server.py` / `cli.py` |
| idempotency helper | `ledger.py` |
