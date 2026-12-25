# sqlgate

**A deterministic, fail-closed write gate for LLM-generated SQL, exposed over MCP.**

LLM agents are getting write access to production databases. The moment an agent can
emit `UPDATE`/`INSERT`, "don't run anything dangerous" becomes a safety property you
cannot delegate to the model — a model can be talked out of its own restraint by the
same prompt that produced the SQL. sqlgate moves the decision into code the model
cannot influence: a sqlglot AST whitelist engine, a read-only impact pre-check, and a
pluggable ticketed executor decide whether each statement may auto-execute, must go to
a human, or is rejected outright. **The model cannot talk its way past the gate.**

This is a generalized, dependency-abstracted rewrite of a production system that ran
55 real write statements with zero human intervention while blocking real bypass
attempts. It ships with a 45+ case adversarial regression suite (see
[docs/adversarial-testing.md](docs/adversarial-testing.md)).

We do not claim it is "unbypassable" or "audited." We claim exactly what the tests
demonstrate and what the threat model ([docs/threat-model.md](docs/threat-model.md))
scopes out.

## The five layers

```
LLM SQL ─▶ (1) AST WHITELIST ENGINE ─▶ (2) IMPACT PRE-CHECK ─▶ (3) ROW-COUNT GATES
                fail-closed                read-only COUNT         auto vs approved
          ─▶ (4) TICKETED EXECUTOR ─▶ (5) IDEMPOTENCY (caller-side ledger)
                audit + rollback
```

1. **AST whitelist engine** (`rules.py` + `template.py`) — hard rules + declarative
   template matching. Only modeled clauses/identifiers pass; everything else is
   parked or rejected. Whitelist, never blacklist (see
   [why](docs/architecture.md#why-whitelist-not-blacklist)).
2. **Impact pre-check** (`precheck.py` + `channels/`) — derive a `SELECT COUNT(*)`
   from each UPDATE's own table + WHERE and run it read-only, so the gate measures
   what the statement will actually touch.
3. **Row-count gates** (`pipeline.py`) — `≤ auto_max_rows` may auto-execute; above it,
   or on any pre-check mismatch, the batch parks for a human. An absolute
   `approved_max_rows` ceiling even a human cannot bypass.
4. **Ticketed executor** (`executor.py` + `executors/`) — pluggable execution with an
   audit trail and rollback. Ships with a safe `dryrun` default.
5. **Idempotency** (`ledger.py`, documented in [docs/idempotency.md](docs/idempotency.md))
   — a caller-side ledger so re-fetched work items can't be credited twice.

## Decision table

Every batch resolves to exactly one terminal decision:

| decision | meaning |
|---|---|
| `rejected` | hard-rule violation (bad type / no WHERE / tautology / unmodeled clause / SRF / parse fail). No ticket. **Human approval CANNOT lift this.** |
| `needs_human_review` | off-template, wrong shape, over the auto row limit, or pre-check mismatch. Ticket created (or would be) and parked for a human. |
| `auto_executed` | matched a whitelist template, `≤ auto_max_rows`, pre-check consistent → executed via the executor. |
| `approved_executed` | off-template but human-approved bypass that passed all HARD guards → executed. |
| `execution_unknown` | execution was dispatched but the final state is not confirmed. **Never retry the same batch.** |

### Hard guards `approved=True` can NEVER bypass

1. `rejected` — categorically dangerous SQL.
2. The executor/engine reported the SQL itself is broken.
3. The pre-check could not measure impact (read channel failed / returned nothing).
4. The absolute ceiling: any statement whose measured/declared impact `> approved_max_rows`.

Human approval only downgrades *soft* blockers (off-template shape, over `auto_max_rows`,
count mismatch) to warnings. It can never touch the four hard guards above.

## 60-second quickstart

The default configuration is `SQLGATE_EXECUTOR=dryrun` + `SQLGATE_READ_CHANNEL=fake`.
That combination is harmless: the `dryrun` executor writes to nothing and the `fake`
channel returns a constant count. You can walk the entire green path — rules,
pre-check, "execute" — without a database.

sqlgate is not on PyPI yet, so install it from a clone (the example policy the commands
below rely on lives in the repo too):

```bash
git clone https://github.com/asd3358123/sqlgate && cd sqlgate
pip install -e ".[dev]"

# A statement that matches the wallet_credit template -> auto (rule-level verdict, no DB touched)
sqlgate check --db main \
  --sql "UPDATE wallets SET credits = credits + 100 WHERE user_id = 42"

# Something off-template -> needs_human_review
sqlgate check --db main \
  --sql "UPDATE wallets SET credits = 99999 WHERE user_id = 42"

# Something categorically dangerous -> rejected (approval cannot lift it)
sqlgate check --db main \
  --sql "DELETE FROM wallets WHERE user_id = 1"

# Run the full pipeline against the example policy with the safe defaults:
sqlgate submit --db main --title demo \
  --sql "UPDATE wallets SET credits = credits + 100 WHERE user_id = 42"
```

> The auto lane is a **no-op** until you configure a real executor. `pip install &&
> submit` never writes to a database on its own. See [.env.example](.env.example) to
> wire up a real executor (`archery` / `postgres`) and a real read channel
> (`superset` / `postgres`). A real executor with a fake pre-check is a fail-open
> configuration and sqlgate **refuses to start** in that combination.

See [`examples/demo.sh`](examples/demo.sh) for a scripted walk through every reachable
decision.

## Use it from an MCP client (Claude Code, etc.)

sqlgate exposes a FastMCP server named `sqlgate` with the tools `sqlgate_check_sql`,
`sqlgate_submit_sql`, `sqlgate_submit_sql_approved`, `sqlgate_get_status`, and
`sqlgate_list_pending`. Minimal client config:

```json
{
  "mcpServers": {
    "sqlgate": {
      "command": "python",
      "args": ["-m", "sqlgate.server"],
      "env": {
        "SQLGATE_POLICY": "/absolute/path/to/policies/example.yaml",
        "SQLGATE_EXECUTOR": "dryrun",
        "SQLGATE_READ_CHANNEL": "fake"
      }
    }
  }
}
```

Full snippet: [`examples/mcp-config.json`](examples/mcp-config.json).

## Writing your own policy

The engine is not hardcoded to any schema. Point it at a YAML policy that lists your
databases, whitelisted tables, and templates. [`policies/example.yaml`](policies/example.yaml)
is a fully worked generic subscriptions-style app that exercises every built-in
matcher — copy it, rename tables/columns, delete what you don't need. Anything **not**
described by a template can never take the auto lane.

The template DSL and the matcher library are documented in
[docs/architecture.md](docs/architecture.md#the-template-dsl).

## Documentation

- [docs/architecture.md](docs/architecture.md) — the five layers in depth, the
  decision state machine, why whitelist-not-blacklist, and the template DSL guide.
- [docs/adversarial-testing.md](docs/adversarial-testing.md) — the bypass catalog:
  every attack shape the regression suite covers, why a naive checker misses it, and
  the fix.
- [docs/threat-model.md](docs/threat-model.md) — what sqlgate defends against and,
  honestly, what it does **not**.
- [docs/idempotency.md](docs/idempotency.md) — the ledger pattern, the
  `execution_unknown` never-retry rule, and batch-atomicity tradeoffs.
- [SECURITY.md](SECURITY.md) — how to report a vulnerability.

## Releasing

Publishing to PyPI is automated by [`.github/workflows/publish.yml`](.github/workflows/publish.yml)
via **Trusted Publishing** (OIDC) — no API token is ever stored in the repo. Nothing has been
published yet; do the one-time setup first, then every release is a tag push.

**One-time — register the trusted publisher on PyPI:**

1. Create the project on PyPI (a first manual upload, or reserve the name), then go to
   **PyPI → your project → Settings → Publishing → Add a trusted publisher → GitHub**.
2. Fill in: **Owner** `asd3358123`, **Repository** `sqlgate`, **Workflow name**
   `publish.yml`, **Environment** `pypi`.
3. In this repo: **Settings → Environments → New environment → `pypi`** (the name the
   workflow's `publish` job runs in). Optionally add a required reviewer so a release
   waits for your approval.

**Each release:**

```bash
# bump version in pyproject.toml + sqlgate/__init__.py and update CHANGELOG.md first, then:
git tag v0.2.0
git push origin v0.2.0
```

The tag triggers the workflow: it builds the sdist + wheel, runs `twine check`, and
publishes to PyPI through OIDC. Watch it under the repo's **Actions** tab. To dry-run the
build locally first: `python -m build && twine check dist/*`.

## License

MIT. See [LICENSE](LICENSE).
