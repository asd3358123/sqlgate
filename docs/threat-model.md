# Threat model

sqlgate has a narrow, specific job: decide whether an **LLM's own** proposed
`UPDATE`/`INSERT` statements may auto-execute against a database. This document states
what that buys you and — just as importantly — what it does not. Read the "does NOT
defend against" section as seriously as the first; a gate that is trusted beyond its
scope is worse than no gate.

## Assets

- **Row integrity** of the whitelisted tables (no unbounded or unmeasured mutation).
- **Bounded blast radius** — no single auto-executed statement touches more rows than
  policy allows.
- **An audit trail** for every write that runs through a ticketed executor.

## Adversary

The primary adversary is **the LLM itself, plus whatever influences it** — a crafted
user prompt, a poisoned document in a RAG context, a compromised upstream tool that
feeds the model text. The model can emit arbitrary SQL and arbitrary natural-language
justifications for it. The core assumption is that the safety decision must not depend
on the model's cooperation: sqlgate's verdict is a deterministic function of the SQL's
AST and a static policy, computed in code the model does not get to run.

## The load-bearing assumption: sqlgate is the agent's only write path

Everything below rests on one deployment premise: **the sqlgate tool is the agent's
single route to the database.** sqlgate gates the statements that flow *through it*; it
has no opinion about statements that go around it. If the same agent can open a shell,
holds a second database credential, or can call another tool that writes, it can reach
the database without ever consulting the gate — and no amount of AST analysis inside
sqlgate prevents that. This is not a defect in sqlgate; it is the boundary of what a
tool-shaped gate *can* cover (see "Where sqlgate sits" in
[docs/architecture.md](architecture.md)).

Make the premise real by architecture, not trust: keep the actual database credentials
**inside the executor**, and hand the agent nothing but the gated tool. An agent that
has no DB password and exactly one write tool has no second door to try. Verifying this
premise — that the agent's identity cannot write to the target database by any path
except the executor's credentials — is the single most important thing to get right
when deploying sqlgate. If you cannot establish it, the guarantees in the next section
do not hold.

## What sqlgate defends against

- **Model self-restraint failure.** The gate does not ask the model to behave. A
  jailbreak that convinces the model to "just run this cleanup" still faces the same
  deterministic checks; persuasion is not an input to the verdict.
- **Dangerous statement classes.** `DELETE`, DDL, `TRUNCATE`, `UPDATE` without a WHERE,
  and tautological WHEREs are `rejected` — no ticket, and human approval cannot lift
  them.
- **Clause-smuggling.** CTE-hidden writes, `UPDATE...FROM`, `RETURNING`, `ON CONFLICT
  DO UPDATE` — anything outside the per-statement clause whitelist is rejected. Because
  it is a whitelist, syntax sqlglot has not modeled yet fails closed.
- **Identifier confusion.** Quoted, schema-qualified, aliased, `ONLY`, and
  table-qualified identifiers cannot silently pass for a whitelisted table/column; they
  park for a human.
- **Row-count blindspots.** Set-returning functions in INSERT VALUES,
  `INSERT...SELECT`, and unmeasurable UPDATEs are rejected because their true impact
  cannot be statically bounded — the count gate is never trusted to catch an
  effect-vs-syntax mismatch.
- **Impact surprises.** An UPDATE that matches a template but would touch more than
  `auto_max_rows` real rows (measured by the read-only pre-check) leaves the auto lane;
  above `approved_max_rows` even a human-approved bypass is blocked.
- **Fail-open misconfiguration.** Pairing a real executor with a faked pre-check is
  refused at startup, so you cannot accidentally run writes while measuring nothing.
- **Double execution after an ambiguous dispatch.** Once a statement is dispatched, any
  lost confirmation resolves to `execution_unknown` (terminal, never retried) rather
  than bubbling up an exception that would tempt a re-send.

## What sqlgate does NOT defend against

Be honest with yourself about each of these. None is a bug; each is out of scope by
design, and several require a control that lives elsewhere.

- **TOCTOU between the pre-check and execution.** The pre-check measures impact at time
  T; execution happens at time T+δ. If the underlying rows change in between (a
  concurrent write, a row inserted that now matches the WHERE), the executed impact can
  differ from the measured impact. sqlgate narrows this window and caps the worst case
  with `approved_max_rows`, but it does not take a lock across the two phases. For
  strict guarantees, run the write inside a transaction that re-asserts the predicate,
  or accept the residual risk within the ceiling.
- **An agent with a second write path.** If the agent can reach the database by any
  route other than the gated tool — a shell, a stray DB credential, another
  write-capable tool — it simply does not use sqlgate, and nothing sqlgate does applies.
  This is the flip side of the load-bearing assumption above: closing it is a deployment
  responsibility (scope the executor's credentials so they are the *only* ones the
  agent's identity can write with), not something the gate can enforce from inside.
- **A compromised host or environment.** sqlgate runs client-side of the database. An
  attacker with code execution on the host, or the ability to set environment variables,
  can point it at a different executor, supply different credentials, or bypass it
  entirely. The gate assumes its own process and env are trusted. Protect them with the
  same rigor as any service that holds database credentials.
- **Malicious policy edits.** The policy *is* the security boundary. Anyone who can edit
  `policies/*.yaml` can widen the whitelist, add a permissive template, or raise the row
  ceilings. Treat the policy as code: review it, put it under version control, and
  restrict write access. sqlgate validates a policy's internal consistency; it cannot
  judge whether a template you added is a good idea.
- **App-layer SQL injection.** Out of scope. sqlgate gates statements the LLM *itself*
  composes; it is not a WAF for user-supplied input flowing into your application's own
  queries. If your app concatenates user input into SQL, fix that with parameterized
  queries — sqlgate never sees those statements.
- **Executor / backend compromise.** If the ticketed backend (e.g. Archery) or the
  target database is itself compromised, the audit trail and the execution it records
  cannot be trusted. sqlgate's guarantees end at the executor boundary.
- **Multi-writer ledger races.** The idempotency ledger (`ledger.py`) is per-file /
  per-machine. Two processes with two files will both consider the same id "new," so it
  gives **no** cross-writer protection. For multi-writer setups, replace it with a
  shared, uniquely-constrained database table (see
  [docs/idempotency.md](idempotency.md)).
- **Semantic correctness of an approved bypass.** Human approval downgrades soft
  blockers to warnings. If a human approves an off-template statement that is
  syntactically fine but *wrong* (credits the correct row with the wrong amount),
  sqlgate enforces only the hard guards — the blast-radius ceilings and the dangerous
  classes — not business correctness.
- **Data exfiltration via reads.** sqlgate gates writes. The read channel it uses for
  the pre-check runs `SELECT COUNT(*)` only, but sqlgate is not a general read-side
  access control. If your concern is reads, that is a different control.

## Trust boundaries at a glance

```
   [ LLM + its influences ]   <- untrusted; can emit any SQL and any justification
             │  proposes SQL
             │  (MUST be the only write path to the DB — see load-bearing assumption)
             ▼
   ┌───────────────────────┐
   │  sqlgate process       │  <- trusted: its own code, its env, its policy file
   │  (rules, precheck,     │     A compromise here is out of scope.
   │   pipeline, executor)  │
   └───────────────────────┘
             │  read-only COUNT           │  dispatched write (executor holds the DB creds,
             ▼                            ▼   not the agent)
   [ read channel / replica ]     [ ticketed executor + DB ]  <- trusted backend;
                                                                 compromise is out of scope

   ✗ any arrow from the agent to the DB that skips the sqlgate box is a broken
     deployment, not a defended case.
```

If any assumption above does not hold in your deployment, sqlgate's guarantees weaken
accordingly. Deploy it as one deterministic layer in a defense-in-depth stack, not as a
single point of trust.
