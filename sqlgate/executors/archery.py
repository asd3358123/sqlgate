"""ArcheryExecutor -- ticketed execution through an Archery instance.

Archery (https://github.com/hhyo/Archery) is a SQL audit/execution platform. Every
write here becomes a workflow: submitted, engine-reviewed (goInception/soar), passed
through the human approval chain by a dedicated approver account, executed, and left
with a rollback statement in Archery's audit log. That external trail is the reason
to prefer this backend over PostgresExecutor in production.

This file is a generalized port of the production Archery MCP server:
- ``ArcheryClient`` -- the v1.14 SimpleJWT REST client (token caching, workflow
  submit/audit/execute/poll), ported verbatim in behavior.
- ``ArcheryExecutor`` -- the submit -> engine-review -> multi-level audit -> execute
  -> poll orchestration, including the crash-safety contract that once a workflow is
  dispatched, no error is ever raised (only ``unknown=True`` is returned).

Per-db instance/group routing comes from env ``ARCHERY_DB_MAP`` (JSON), e.g.
``{"main": {"instance_id": 1, "group_id": 2, "db_name": "app_main"}}`` -- ``db_name``
defaults to the logical db name.
"""
import json
import os
import time

from .base import ExecOutcome, Executor

DEFAULT_TIMEOUT = 120
# Prod approval chains are multi-level (e.g. CLI -> Manage). Each ``audit pass`` only
# advances ONE level, so we loop until the workflow leaves ``workflow_manreviewing``.
# Passing once would stall at the second level and execute would be rejected.
MAX_AUDIT_LEVELS = 5


class ArcheryError(RuntimeError):
    pass


def _requests():
    try:
        import requests
    except ImportError as e:  # pragma: no cover - optional dep
        raise RuntimeError(
            "ArcheryExecutor needs requests: run pip install -e '.[superset]' in your sqlgate clone"
        ) from e
    return requests


class ArcheryClient:
    """Archery REST API client (v1.14, SimpleJWT).

    Build one instance per role (submitter / approver); credentials come from
    ``ARCHERY_*`` env vars.
    """

    def __init__(self, base_url: str, username: str, password: str):
        self.base_url = base_url.rstrip("/")
        self.username = username
        self._password = password
        self._token: str | None = None
        self._token_ts = 0.0

    @classmethod
    def from_env(cls, role: str) -> "ArcheryClient":
        """role in {submitter, approver}; credentials from ARCHERY_* env vars."""
        url = os.environ.get("ARCHERY_URL")
        user = os.environ.get(f"ARCHERY_{role.upper()}_USER")
        password = os.environ.get(f"ARCHERY_{role.upper()}_PASS")
        if not url or not user or not password:
            raise RuntimeError(
                f"ARCHERY_URL / ARCHERY_{role.upper()}_USER / ARCHERY_{role.upper()}_PASS are not set"
            )
        return cls(url, user, password)

    def _access_token(self) -> str:
        # Access tokens are short-lived; reuse within 10 minutes, otherwise refetch.
        if self._token and time.time() - self._token_ts < 600:
            return self._token
        requests = _requests()
        r = requests.post(
            f"{self.base_url}/api/auth/token/",
            json={"username": self.username, "password": self._password},
            timeout=DEFAULT_TIMEOUT,
        )
        if r.status_code != 200:
            raise ArcheryError(f"token request failed HTTP {r.status_code}: {r.text[:200]}")
        token = str(r.json()["access"])
        self._token = token
        self._token_ts = time.time()
        return token

    def _request(self, method: str, path: str, **kw) -> dict:
        requests = _requests()
        headers = {"Authorization": f"Bearer {self._access_token()}"}
        r = requests.request(
            method, f"{self.base_url}{path}", headers=headers, timeout=DEFAULT_TIMEOUT, **kw
        )
        if r.status_code >= 400:
            raise ArcheryError(f"{method} {path} HTTP {r.status_code}: {r.text[:500]}")
        return r.json()

    # ---------- workflow ----------

    def submit_workflow(self, *, workflow_name: str, instance_id: int, group_id: int,
                        db_name: str, sql_content: str) -> dict:
        """Submit a SQL workflow; submitting runs the engine check and builds the
        approval chain. Returns a dict with workflow_id / review_content."""
        payload = {
            "workflow": {
                "workflow_name": workflow_name,
                "group_id": group_id,
                "instance": instance_id,
                "db_name": db_name,
                "is_backup": True,
                "demand_url": "",
                # The serializer reads this field by direct key access (not .get);
                # omitting it returns HTTP 400.
                "is_offline_export": 0,
            },
            "sql_content": sql_content,
        }
        return self._request("POST", "/api/v1/workflow/", json=payload)

    def audit_workflow(self, workflow_id: int, audit_type: str = "pass", remark: str = "") -> dict:
        """Audit a workflow. 'pass' requires the auditor to be in the current
        approval group; 'cancel' (abort) is limited to the original submitter."""
        return self._request("POST", "/api/v1/workflow/audit/", json={
            "engineer": self.username,
            "workflow_id": workflow_id,
            "workflow_type": 2,
            "audit_type": audit_type,
            "audit_remark": remark or audit_type,
        })

    def execute_workflow(self, workflow_id: int) -> dict:
        """Execute an approved workflow (mode=auto, enters the execution queue)."""
        return self._request("POST", "/api/v1/workflow/execute/", json={
            "engineer": self.username,
            "workflow_id": workflow_id,
            "workflow_type": 2,
            "mode": "auto",
        })

    def get_workflow(self, workflow_id: int) -> dict:
        data = self._request("GET", f"/api/v1/workflow/?workflow_id={workflow_id}")
        results = data.get("results") or []
        if not results:
            raise ArcheryError(f"workflow {workflow_id} not found or not visible")
        return results[0]

    def get_workflow_logs(self, workflow_id: int) -> dict:
        return self._request("POST", "/api/v1/workflow/log/", json={
            "workflow_id": workflow_id, "workflow_type": 2,
        })

    def list_workflows(self, **filters) -> dict:
        qs = "&".join(f"{k}={v}" for k, v in filters.items())
        return self._request("GET", f"/api/v1/workflow/?{qs}")

    def wait_for_status(self, workflow_id: int, timeout: int = 180, interval: int = 3) -> str:
        """Poll the workflow until it reaches a terminal state
        (finish/exception/abort) or times out; return the last status seen."""
        terminal = {"workflow_finish", "workflow_exception", "workflow_abort"}
        deadline = time.time() + timeout
        status = ""
        while time.time() < deadline:
            status = self.get_workflow(workflow_id)["workflow"]["status"]
            if status in terminal:
                return status
            time.sleep(interval)
        return status


class ArcheryExecutor(Executor):
    def __init__(self, submitter: ArcheryClient, approver: ArcheryClient,
                 db_map: dict[str, dict], max_audit_levels: int = MAX_AUDIT_LEVELS):
        self._submitter = submitter
        self._approver = approver
        self._db_map = db_map
        self._max_audit_levels = max_audit_levels
        # dry_run submits a workflow to read the engine review; caching it lets a
        # following execute() reuse that ticket instead of creating a second one.
        self._pending: dict[tuple[str, str, str], dict] = {}

    @classmethod
    def from_env(cls, policy=None) -> "ArcheryExecutor":
        submitter = ArcheryClient.from_env("submitter")
        approver = ArcheryClient.from_env("approver")
        db_map = json.loads(os.environ.get("ARCHERY_DB_MAP", "{}"))
        return cls(submitter, approver, db_map)

    def _cfg(self, db: str) -> dict:
        try:
            return self._db_map[db]
        except KeyError:
            raise ArcheryError(
                f"no ARCHERY_DB_MAP entry for db '{db}'; set instance_id/group_id"
            ) from None

    def _submit(self, db: str, sql: str, title: str) -> dict:
        cfg = self._cfg(db)
        return self._submitter.submit_workflow(
            workflow_name=title,
            instance_id=cfg["instance_id"],
            group_id=cfg["group_id"],
            db_name=cfg.get("db_name", db),
            sql_content=sql,
        )

    @staticmethod
    def _review(wf: dict) -> tuple[dict[int, int], bool]:
        """Return (estimated_rows 1-based, engine_error). The engine's per-statement
        affected_rows estimate; engine_error is True on autoreviewwrong or errlevel>=2."""
        review_rows = json.loads(wf.get("review_content") or "[]")
        est = {i: (row.get("affected_rows") or 0) for i, row in enumerate(review_rows, 1)}
        engine_error = wf["workflow"]["status"] == "workflow_autoreviewwrong" or any(
            (row.get("errlevel") or 0) >= 2 for row in review_rows
        )
        return est, engine_error

    def dry_run(self, db: str, sql: str, title: str) -> ExecOutcome:
        # dry_run == submit + read engine review, no execute. Submitting is the only
        # way to get the engine's row estimate, so it does create a (never-executed)
        # ticket; we cache it for a subsequent execute().
        try:
            wf = self._submit(db, sql, title)
        except Exception as e:  # noqa: BLE001 - nothing dispatched
            return ExecOutcome(ok=False, status="submit_error", ticket_id=None,
                               estimated_rows=None, error=str(e))
        wfid = wf["workflow_id"]
        self._pending[(db, sql, title)] = wf
        est, engine_error = self._review(wf)
        status = wf["workflow"]["status"]
        if engine_error:
            return ExecOutcome(ok=False, status=status, ticket_id=wfid,
                               estimated_rows=est, error="engine review reported an error")
        return ExecOutcome(ok=True, status=status, ticket_id=wfid, estimated_rows=est)

    def execute(self, db: str, sql: str, title: str) -> ExecOutcome:
        key = (db, sql, title)
        wf = self._pending.pop(key, None)
        if wf is None:
            try:
                wf = self._submit(db, sql, title)
            except Exception as e:  # noqa: BLE001 - nothing dispatched
                return ExecOutcome(ok=False, status="submit_error", ticket_id=None,
                                   estimated_rows=None, error=str(e))
        wfid = wf["workflow_id"]
        est, engine_error = self._review(wf)

        # Engine-error hard guard: even an approved bypass never runs SQL the engine
        # flagged as broken. Not dispatched -> safe, not unknown.
        if engine_error:
            return ExecOutcome(ok=False, status=wf["workflow"]["status"], ticket_id=wfid,
                               estimated_rows=est,
                               error="engine review reported an error; not executed")

        # ---- multi-level audit (still pre-dispatch: any failure leaves the ticket
        # parked in Archery, which is a safe state) ----
        status = wf["workflow"]["status"]
        try:
            for _ in range(self._max_audit_levels):
                if status != "workflow_manreviewing":
                    break
                self._approver.audit_workflow(wfid, "pass", "sqlgate approved")
                status = self._submitter.get_workflow(wfid)["workflow"]["status"]
        except Exception as e:  # noqa: BLE001 - audit failed == nothing executed; parked is safe
            return ExecOutcome(ok=False, status=status, ticket_id=wfid, estimated_rows=est,
                               error=f"audit failed, ticket parked in Archery: {e}")
        if status != "workflow_review_pass":
            return ExecOutcome(ok=False, status=status, ticket_id=wfid, estimated_rows=est,
                               error=f"did not reach review_pass (last status {status}); parked")

        # ---- dispatch ----
        # execute_workflow may time out yet still have queued the job, so a failure
        # here cannot be treated as "did not run": report unknown, not a plain fail.
        try:
            self._approver.execute_workflow(wfid)
        except Exception as e:  # noqa: BLE001 - may already be queued
            return ExecOutcome(ok=False, status="unknown", ticket_id=wfid, estimated_rows=est,
                               unknown=True,
                               error=f"execute dispatch failed; verify ticket {wfid} in Archery, "
                                     f"do not resubmit: {e}")

        # DISPATCHED. Once execute_workflow returns, the SQL is already in Archery's
        # execution queue. From here NO exception may escape -- the caller would see a
        # bare tool error without the workflow id and likely resubmit the same batch
        # (e.g. credit a wallet twice). Everything below collapses to unknown=True.
        try:
            final = self._submitter.wait_for_status(wfid)
        except Exception as e:  # noqa: BLE001 - dispatched; any failure is "result unknown"
            return ExecOutcome(ok=False, status="unknown", ticket_id=wfid, estimated_rows=est,
                               unknown=True,
                               error=f"dispatched but status poll failed; verify ticket {wfid}, "
                                     f"do not resubmit: {e}")
        if final == "workflow_finish":
            return ExecOutcome(ok=True, status=final, ticket_id=wfid, estimated_rows=est)
        # Any non-finish state AFTER dispatch is execution_unknown, never a retryable
        # failure: a multi-statement workflow may have partially committed (first
        # statement credited, second failed), and abort/exception/timeout all leave
        # "ran, uncertain". Do not assume Archery rolls the whole batch back -- that
        # depends on the instance's execution mode. Force a human to verify.
        return ExecOutcome(ok=False, status=final, ticket_id=wfid, estimated_rows=est,
                           unknown=True,
                           error=f"dispatched, final status {final}; verify ticket {wfid} for "
                                 f"partial execution, do not resubmit")

    # ---- optional capabilities ----

    def get_status(self, ticket_id: str | int) -> dict:
        wf = self._submitter.get_workflow(int(ticket_id))
        return {
            "workflow_id": wf["workflow_id"],
            "name": wf["workflow"]["workflow_name"],
            "db_name": wf["workflow"]["db_name"],
            "status": wf["workflow"]["status"],
            "engineer": wf["workflow"]["engineer"],
            "create_time": wf["workflow"]["create_time"],
            "review_content": wf.get("review_content"),
            "execute_result": wf.get("execute_result"),
        }

    def list_pending(self) -> dict:
        data = self._submitter.list_workflows(
            workflow__status="workflow_manreviewing", page_size=50
        )
        return {
            "count": data.get("count", 0),
            "workflows": [
                {
                    "workflow_id": item["workflow_id"],
                    "name": item["workflow"]["workflow_name"],
                    "db_name": item["workflow"]["db_name"],
                    "engineer": item["workflow"]["engineer"],
                    "create_time": item["workflow"]["create_time"],
                }
                for item in data.get("results", [])
            ],
        }
