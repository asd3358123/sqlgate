"""Policy schema (pydantic v2) + loader.

The policy is the whitelist. It declares which databases and tables may be
auto-mutated, the row-count ceilings, and the templates that describe the exact
shape an UPDATE/INSERT must take to earn the auto lane. Anything no template
describes can never auto-execute.

Loading is fail-closed: a template pointing at a non-whitelisted table, an
unknown matcher name, a duplicate id, or ``auto_max_rows > approved_max_rows`` is
a configuration error that aborts the load — never a silent pass. ``extra="forbid"``
on every model turns a typo in the policy file into an error rather than an
ignored, and therefore unenforced, field.
"""
from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import template as _template


class Limits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_statements: int = 200      # hard cap on statements per batch
    auto_max_rows: int = 10        # per-statement impact above this leaves the auto lane
    approved_max_rows: int = 1000  # absolute ceiling; even a human bypass is blocked above this


class DatabasePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tables: list[str] = Field(default_factory=list)


class IdentitySubquery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    table: str
    id_column: str
    email_column: str
    # zero-or-more <column>: <int> equality filters, all required in the subquery
    extra_eq: dict[str, int] = Field(default_factory=dict)


class ValueShape(BaseModel):
    model_config = ConfigDict(extra="forbid")

    identity_subquery: IdentitySubquery | None = None


class ColumnConstraint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    matcher: str


class UpdateSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # SET columns must be a subset of this set
    subset_of: list[str] = Field(default_factory=list)
    # A column listed here is REQUIRED: it must appear in SET and its value must
    # satisfy the matcher. subset_of columns without a constraint are optional.
    constraints: dict[str, ColumnConstraint] = Field(default_factory=dict)


class WhereMatcher(BaseModel):
    model_config = ConfigDict(extra="forbid")

    matcher: str


class InsertColumns(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # INSERT column list must equal this set (order-insensitive)
    equals: list[str] = Field(default_factory=list)


class Template(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    statement: Literal["update", "insert"]
    table: str
    database: str | None = None      # optional; restrict this template to one logical db
    set: UpdateSet | None = None
    where: WhereMatcher | None = None
    columns: InsertColumns | None = None

    @model_validator(mode="after")
    def _check_shape(self) -> "Template":
        if self.statement == "update" and self.where is None:
            raise ValueError(f"template {self.id!r}: update template requires a where matcher")
        if self.statement == "insert" and self.columns is None:
            raise ValueError(f"template {self.id!r}: insert template requires columns.equals")
        return self

    def matcher_names(self) -> list[str]:
        names: list[str] = []
        if self.where is not None:
            names.append(self.where.matcher)
        if self.set is not None:
            names.extend(cc.matcher for cc in self.set.constraints.values())
        return names


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int
    limits: Limits = Field(default_factory=Limits)
    databases: dict[str, DatabasePolicy] = Field(default_factory=dict)
    value_shapes: ValueShape | None = None
    templates: list[Template] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate(self) -> "Policy":
        if self.limits.auto_max_rows > self.limits.approved_max_rows:
            raise ValueError(
                f"auto_max_rows ({self.limits.auto_max_rows}) must not exceed "
                f"approved_max_rows ({self.limits.approved_max_rows})"
            )
        seen: set[str] = set()
        for t in self.templates:
            if t.id in seen:
                raise ValueError(f"duplicate template id: {t.id!r}")
            seen.add(t.id)
            # Table must be whitelisted. If the template pins a database, require
            # the table there; otherwise it may live in any declared database.
            if t.database is not None:
                dbp = self.databases.get(t.database)
                if dbp is None:
                    raise ValueError(
                        f"template {t.id!r}: unknown database {t.database!r}"
                    )
                whitelisted = t.table in dbp.tables
            else:
                whitelisted = any(t.table in dbp.tables for dbp in self.databases.values())
            if not whitelisted:
                raise ValueError(
                    f"template {t.id!r}: table {t.table!r} is not whitelisted in any database"
                )
            for name in t.matcher_names():
                if name not in _template.MATCHERS:
                    raise ValueError(
                        f"template {t.id!r}: unknown matcher {name!r} "
                        f"(known: {', '.join(sorted(_template.MATCHERS))})"
                    )
        return self

    # ---------- convenience accessors ----------

    def databases_dict(self) -> dict[str, DatabasePolicy]:
        return self.databases

    def whitelist(self, db: str) -> set[str]:
        """Whitelisted tables for a db. Unknown db → empty set (caller checks
        the db exists separately), never a KeyError."""
        dbp = self.databases.get(db)
        return set(dbp.tables) if dbp is not None else set()

    def templates_for(self, db: str, table: str) -> list[Template]:
        """Templates targeting this table, honouring an optional per-template
        database pin. Statement-kind filtering happens in template.match_statement."""
        return [
            t for t in self.templates
            if t.table == table and (t.database is None or t.database == db)
        ]


def load_policy(path: str | Path) -> Policy:
    """Parse a YAML policy file and validate it fail-closed."""
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    return Policy.model_validate(data)
