# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] — 2026-07-23

Initial public release. A generalized, dependency-abstracted rewrite of a production
system that ran 55 real write statements with zero human intervention while blocking
real bypass attempts.

### Added

- **AST whitelist engine** (`rules.py` + `template.py`) — sqlglot-based hard rules and
  declarative template matching over a policy, three-state output (`auto` /
  `needs_human_review` / `rejected`). Clause, identifier, subquery, and INSERT-value
  whitelisting; tautology-family detection; set-returning-function and `INSERT...SELECT`
  rejection; `SqlglotError` (not just `ParseError`) handling.
- **Policy schema** (`config.py`) — pydantic models loaded from YAML, with validation
  for unknown tables/matchers, duplicate template ids, and `auto_max_rows >
  approved_max_rows`. Built-in matcher library with `register_matcher` extension.
- **Impact pre-check** (`precheck.py` + `channels/`) — `SELECT COUNT(*)` derived from
  each UPDATE's table + WHERE, run read-only. `ReadChannel` abstraction with `superset`,
  `postgres` (read replica), and `fake` implementations.
- **Pipeline** (`pipeline.py`) — the auto/approved row-count gates, the four hard guards
  human approval can never bypass, and the `execution_unknown` mapping.
- **Pluggable executors** (`executor.py` + `executors/`) — `dryrun` (safe default),
  `archery` (ticketed, audited), and `postgres` (direct) backends, with the fail-closed
  safety coupling that refuses a real executor paired with a faked pre-check.
- **MCP server + CLI** (`server.py`, `cli.py`) — FastMCP tools `sqlgate_check_sql`,
  `sqlgate_submit_sql`, `sqlgate_submit_sql_approved`, `sqlgate_get_status`,
  `sqlgate_list_pending`; `python -m sqlgate.cli check|submit|status`.
- **Idempotency ledger** (`ledger.py`) — a dependency-free single-writer processed-id
  record for the "no double-credit" pattern.
- **Example policy** (`policies/example.yaml`) — a generic subscriptions-style app that
  exercises every built-in matcher.
- **Adversarial regression suite** (`tests/`) — 45+ cases covering the bypass catalog,
  the row-count gates, the approved-bypass hard guards, and `execution_unknown` mapping.
- **Docs** — architecture, adversarial-testing catalog, threat model, and idempotency
  guide.

[0.1.0]: https://github.com/asd3358123/sqlgate/releases/tag/v0.1.0
