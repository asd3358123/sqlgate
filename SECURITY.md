# Security policy

## Reporting a vulnerability

If you find a way to make sqlgate auto-execute (or approve) a statement it should have
rejected or parked — a bypass of the AST whitelist, the row-count gates, the hard
guards, or the fail-open startup refusal — please report it **privately** rather than
opening a public issue.

Email: **asd3358123@gmail.com**

Please include:

- the statement(s) and the database/policy used (the [example policy](policies/example.yaml)
  is ideal if it reproduces there);
- the decision you got vs. the decision you expected;
- the sqlglot and sqlgate versions.

A minimal reproducer as a failing test against `policies/example.yaml` is the most
useful thing you can send — it drops straight into the adversarial suite.

We aim to acknowledge reports within a few days. There is no bug-bounty program; this is
a best-effort open-source project.

## Scope

In scope: bypasses of the gate's decision logic — anything that turns a `rejected` or
`needs_human_review` shape into `auto_executed`/`approved_executed`, defeats a hard
guard, or evades the impact pre-check.

Out of scope (see [docs/threat-model.md](docs/threat-model.md) for the reasoning): a
compromised host/environment, malicious policy edits, app-layer SQL injection in the
calling application, executor/backend compromise, and multi-writer ledger races. These
are deliberate non-goals, not undisclosed weaknesses.

## Supported versions

sqlgate is pre-1.0. Security fixes are applied to the latest released version only.

| version | supported |
|---|---|
| 0.2.x | ✅ |
| < 0.2.0 | ❌ |
