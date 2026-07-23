"""Idempotency ledger (layer 5, optional helper).

A tiny, dependency-free record of work items already processed, so a caller can
filter them out of the next fetch. This is the "no double-credit" defense: after a
batch executes, ack its source ids; the next run's ``filter_new`` drops anything
already acked, so a re-fetch of the same rows cannot be credited twice.

Storage is a JSON file ``{id: iso_timestamp}``. Entries older than ``ttl_days`` are
pruned when the ledger loads.

LIMITATION (read this): the ledger is per-file / per-machine. It gives NO protection
across multiple writers or hosts -- two processes with two files will both see an id
as new. For multi-writer setups, replace this with a shared database table
(a unique-constrained ``processed_ids`` table). That is out of scope here.
"""
import json
import os
import tempfile
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path


class Ledger:
    def __init__(self, path: str | Path, ttl_days: int = 30):
        self.path = Path(path)
        self.ttl_days = ttl_days
        self._data: dict[str, str] = self._load()

    def _load(self) -> dict[str, str]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return {}
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.ttl_days)
        kept: dict[str, str] = {}
        for key, ts in raw.items():
            try:
                when = datetime.fromisoformat(ts)
            except (TypeError, ValueError):
                continue  # drop unparseable entries
            if when >= cutoff:
                kept[key] = ts
        return kept

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Atomic write: never leave a half-written ledger on crash.
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._data, f)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def ack(self, ids: Iterable[str]) -> list[str]:
        """Persist ids as processed. Return the ids that were newly acked (i.e. not
        already present), in input order."""
        now = datetime.now(timezone.utc).isoformat()
        newly: list[str] = []
        for i in ids:
            if i not in self._data:
                self._data[i] = now
                newly.append(i)
        if newly:
            self._save()
        return newly

    def is_acked(self, id: str) -> bool:
        return id in self._data

    def filter_new(self, ids: Iterable[str]) -> list[str]:
        """Return the ids that have NOT been acked yet, in input order."""
        return [i for i in ids if i not in self._data]
