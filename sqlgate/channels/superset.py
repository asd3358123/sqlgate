"""Superset SQL Lab read channel.

Runs the derived COUNT(*) queries through Superset's SQL Lab API (read-only) so the
pre-check sees the same production data an operator would. The call shape mirrors the
reference implementation's ``run_counts`` (requests-synchronous port of the Superset
``run_sql`` flow): API login -> CSRF token -> ``/api/v1/sqllab/execute/``.

``requests`` is an optional dependency (``pip install sqlgate[superset]``) and is imported
lazily inside the methods so the base package works without it.
"""
import os
import secrets

from .base import ReadChannel, ReadChannelError, union_all_batches

DEFAULT_TIMEOUT = 90


class SupersetChannel(ReadChannel):
    """Read-only impact pre-check via Superset SQL Lab.

    env: ``SUPERSET_BASE_URL``, ``SUPERSET_USERNAME``, ``SUPERSET_PASSWORD``,
    ``SUPERSET_PROVIDER`` (default ``db``).
    """

    def run_counts(self, db: str, indexed_sqls: list[str]) -> dict[int, int]:
        import requests

        base = os.environ.get("SUPERSET_BASE_URL")
        if not base:
            raise ReadChannelError("SUPERSET_BASE_URL is not set")
        base = base.rstrip("/")
        session = requests.Session()
        token = self._login(session, base)
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        database_id = self._database_id(session, base, headers, db)

        counts: dict[int, int] = {}
        # Batch <=50 COUNTs per UNION ALL to keep the number of requests bounded.
        for batch_sql in union_all_batches(indexed_sqls):
            rows = self._run_sql(session, base, headers, database_id, batch_sql)
            for row in rows:
                counts[int(row["idx"])] = int(row["cnt"])
        return counts

    def _login(self, session, base: str) -> str:
        username = os.environ.get("SUPERSET_USERNAME")
        password = os.environ.get("SUPERSET_PASSWORD")
        if not username or not password:
            raise ReadChannelError("SUPERSET_USERNAME / SUPERSET_PASSWORD are not set")
        r = session.post(f"{base}/api/v1/security/login", json={
            "username": username,
            "password": password,
            "provider": os.environ.get("SUPERSET_PROVIDER", "db"),
            "refresh": False,
        }, timeout=DEFAULT_TIMEOUT)
        if r.status_code != 200 or not r.json().get("access_token"):
            raise ReadChannelError(f"Superset login failed HTTP {r.status_code}: {r.text[:200]}")
        return r.json()["access_token"]

    def _database_id(self, session, base: str, headers: dict, db_name: str) -> int:
        r = session.get(f"{base}/api/v1/database/", headers=headers,
                        params={"q": "(page_size:100)"}, timeout=DEFAULT_TIMEOUT)
        if r.status_code != 200:
            raise ReadChannelError(f"Superset list databases failed HTTP {r.status_code}")
        for row in r.json().get("result", []):
            if row.get("database_name") == db_name:
                return row["id"]
        raise ReadChannelError(f"Superset database not found: {db_name}")

    def _run_sql(self, session, base: str, headers: dict, database_id: int, sql: str) -> list[dict]:
        # The CSRF token must travel alongside its own session cookie, so fetch it on
        # this same session before the execute call.
        csrf_headers = dict(headers)
        r = session.get(f"{base}/api/v1/security/csrf_token/", headers=headers, timeout=DEFAULT_TIMEOUT)
        if r.status_code == 200 and r.json().get("result"):
            csrf_headers["X-CSRFToken"] = r.json()["result"]
            csrf_headers["Referer"] = base + "/"
        payload = {
            "database_id": database_id,
            "sql": sql,
            "queryLimit": 1000,
            "runAsync": False,
            "expand_data": True,
            "schema": "",
            "tab": "sqlgate-precheck",
            "tmp_table_name": "",
            "select_as_cta": False,
            "ctas_method": "TABLE",
            "templateParams": "{}",
            "client_id": f"sg{secrets.token_hex(4)}",
            "sql_editor_id": "1",
        }
        r = session.post(f"{base}/api/v1/sqllab/execute/", headers=csrf_headers,
                         json=payload, timeout=DEFAULT_TIMEOUT)
        if r.status_code >= 400:
            raise ReadChannelError(f"Superset run_sql HTTP {r.status_code}: {r.text[:300]}")
        result = r.json()
        if result.get("status") not in ("success", None):
            raise ReadChannelError(f"Superset query failed: {str(result)[:300]}")
        return result.get("data", [])
