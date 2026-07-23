"""sqlgate CLI — acceptance entry point and manual use:

  python -m sqlgate.cli check  --db <db> --sql "<sql>" [--policy <path>]
  python -m sqlgate.cli submit --db <db> --sql "<sql>" [--title <name>] [--approved] [--policy <path>]
  python -m sqlgate.cli status --ticket-id <id> [--policy <path>]

The policy path defaults to ``$SQLGATE_POLICY`` then ``./policies/example.yaml``.
Executor and read channel come from the environment (default dryrun + fake, the
harmless out-of-the-box combination).
"""
import argparse
import os
import sys

from . import load_env
from .config import load_policy
from .executor import load_channel, load_executor
from . import pipeline

DEFAULT_POLICY = "./policies/example.yaml"


def _print_result(res: dict) -> None:
    for s in res.get("statements", []):
        if s["template"]:
            print(f"stmt {s['index']}: template={s['template']}")
        else:
            print(f"stmt {s['index']}: template=none ({s['reason']})")
    for i, cnt in (res.get("precheck") or {}).items():
        print(f"stmt {i}: precheck={cnt} row" + ("" if cnt == 1 else "s"))
    if res.get("workflow_id"):
        print(f"workflow_id={res['workflow_id']}")
    if res.get("workflow_status"):
        print(f"workflow_status={res['workflow_status']}")
    for reason in res.get("reasons", []):
        print(f"reason: {reason}")
    for warning in res.get("warnings", []):
        print(f"warning: {warning}")
    print(f"decision={res['decision']}")


def main() -> int:
    parser = argparse.ArgumentParser(prog="sqlgate.cli")
    parser.add_argument("--policy", help="policy YAML path (default $SQLGATE_POLICY or ./policies/example.yaml)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    # Allow --policy after the subcommand too (matches the documented usage).
    # SUPPRESS keeps an absent subcommand flag from clobbering the top-level value.
    policy_parent = argparse.ArgumentParser(add_help=False)
    policy_parent.add_argument("--policy", default=argparse.SUPPRESS,
                               help="policy YAML path (default $SQLGATE_POLICY or ./policies/example.yaml)")

    p_check = sub.add_parser("check", parents=[policy_parent], help="rule verdict only, no ticket")
    p_check.add_argument("--db", required=True)
    p_check.add_argument("--sql", required=True)

    p_submit = sub.add_parser("submit", parents=[policy_parent], help="submit through the full pipeline")
    p_submit.add_argument("--db", required=True)
    p_submit.add_argument("--sql", required=True)
    p_submit.add_argument("--title", default="sqlgate-cli")
    p_submit.add_argument("--approved", action="store_true",
                          help="human-authorized bypass: off-template UPDATE/INSERT also executes (hard guards still block)")

    p_status = sub.add_parser("status", parents=[policy_parent], help="look up a ticket's status")
    p_status.add_argument("--ticket-id", required=True)

    args = parser.parse_args()
    load_env()
    policy = load_policy(args.policy or os.environ.get("SQLGATE_POLICY") or DEFAULT_POLICY)

    if args.cmd == "check":
        _print_result(pipeline.check_sql(policy, args.db, args.sql))
    elif args.cmd == "submit":
        executor = load_executor(os.environ.get("SQLGATE_EXECUTOR", ""), policy)
        channel = load_channel(os.environ.get("SQLGATE_READ_CHANNEL", ""), policy)
        _print_result(pipeline.submit_sql(
            policy, args.db, args.sql, args.title,
            approved=args.approved, executor=executor, channel=channel,
        ))
    elif args.cmd == "status":
        executor = load_executor(os.environ.get("SQLGATE_EXECUTOR", ""), policy)
        try:
            wf = executor.get_status(args.ticket_id)
        except NotImplementedError:
            name = (os.environ.get("SQLGATE_EXECUTOR") or "dryrun").strip().lower()
            print(f"status not supported by executor '{name}'")
            return 0
        for key, value in wf.items():
            if key == "execute_result" and value:
                value = str(value)[:500]
            print(f"{key}={value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
