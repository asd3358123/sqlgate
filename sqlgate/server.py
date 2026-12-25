"""sqlgate MCP server.

A FastMCP server named ``sqlgate`` exposing the five gate tools. The policy path
comes from ``SQLGATE_POLICY`` (default ``./policies/example.yaml``); the executor
and read channel come from ``SQLGATE_EXECUTOR`` (default ``dryrun``) and
``SQLGATE_READ_CHANNEL`` (default ``fake``) via the factories in ``sqlgate.executor``,
which enforce the fail-closed "real executor demands a real read channel" coupling.

The MCP SDK is an optional dependency imported lazily, so ``import sqlgate`` and the
CLI never require it; only starting the server does.
"""
import os

from . import load_env
from .config import load_policy
from .executor import load_channel, load_executor
from . import pipeline

DEFAULT_POLICY = "./policies/example.yaml"


def build_mcp():
    """Build the FastMCP app with policy/executor/channel resolved from the
    environment. Imports the MCP SDK lazily with an actionable error."""
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as e:  # pragma: no cover - optional dep
        raise SystemExit(
            "the sqlgate MCP server needs the MCP SDK: run pip install -e '.[mcp]' in your sqlgate clone"
        ) from e

    policy = load_policy(os.environ.get("SQLGATE_POLICY") or DEFAULT_POLICY)
    executor = load_executor(os.environ.get("SQLGATE_EXECUTOR", ""), policy)
    channel = load_channel(os.environ.get("SQLGATE_READ_CHANNEL", ""), policy)
    executor_name = (os.environ.get("SQLGATE_EXECUTOR") or "dryrun").strip().lower()

    mcp = FastMCP("sqlgate")

    @mcp.tool()
    def sqlgate_check_sql(db: str, sql: str) -> dict:
        """Rule-only verdict, no ticket: whitelist-template match each statement and
        return decision auto / needs_human_review / rejected plus per-statement reasons.
        """
        return pipeline.check_sql(policy, db, sql)

    @mcp.tool()
    def sqlgate_submit_sql(db: str, sql: str, title: str) -> dict:
        """Submit a batch through the full pipeline: only an entirely on-template
        batch that clears the row-count + precheck gates auto-executes (auto_executed);
        anything off-template parks for a human (needs_human_review); dangerous SQL is
        rejected with no ticket (rejected). The everyday backfill lane.
        """
        return pipeline.submit_sql(policy, db, sql, title, executor=executor, channel=channel)

    @mcp.tool()
    def sqlgate_submit_sql_approved(db: str, sql: str, title: str) -> dict:
        """Human-authorized bypass — call ONLY after the statement's real impact has
        been measured and the user has explicitly authorized it. Lets an off-template
        UPDATE/INSERT execute (approved_executed). Hard guards approval cannot lift:
        rejected (dangerous) SQL, engine-broken SQL, impact that could not be measured,
        and any impact above approved_max_rows.
        """
        return pipeline.submit_sql(policy, db, sql, title, approved=True, executor=executor, channel=channel)

    @mcp.tool()
    def sqlgate_get_status(ticket_id: str) -> dict:
        """Look up a single ticket's status and review/execution result. Only backends
        with an audit trail support this."""
        try:
            return executor.get_status(ticket_id)
        except NotImplementedError:
            return {"error": f"get_status not supported by executor '{executor_name}'"}

    @mcp.tool()
    def sqlgate_list_pending() -> dict:
        """List tickets currently parked for human review. Only backends with an audit
        trail support this."""
        try:
            return executor.list_pending()
        except NotImplementedError:
            return {"error": f"list_pending not supported by executor '{executor_name}'"}

    return mcp


def main() -> None:
    load_env()
    build_mcp().run()


if __name__ == "__main__":
    main()
