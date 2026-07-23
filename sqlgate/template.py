"""Built-in matcher library + declarative template matching.

A policy template describes the *exact shape* an UPDATE/INSERT must take to earn
the auto lane. This module turns those declarations into AST checks. Matchers are
referenced by string name from the policy; ``MATCHERS`` is the registry and
``register_matcher`` lets callers extend it. ``match_statement`` is the frozen
interface ``rules.evaluate`` calls after the table-whitelist check.

Every matcher enforces the same identifier discipline as the hard rules: an
object is only recognised when written as a *bare lowercase* identifier. Postgres
treats ``"Diamond"`` and ``diamond`` as different columns, so lower-casing before
comparing a template's column set would let an out-of-template column slip through
as if it were in-template. Quoted, schema-qualified, aliased, or table-qualified
names never satisfy a matcher — they fall through to human review, never fail open.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Callable, TYPE_CHECKING

from sqlglot import exp

if TYPE_CHECKING:
    from .config import IdentitySubquery, Policy


# ---------- match context ----------

@dataclass
class MatchCtx:
    """State threaded through every matcher.

    ``column`` is the SET column name a value matcher is currently checking.
    ``identity`` is the policy's resolved identity subquery shape (or None). A
    matcher that references the identity subquery when the policy defines none
    falls back to int-only — it must never crash and never fail open.
    """
    policy: "Policy"
    db: str
    table: str
    column: str | None = None
    identity: "IdentitySubquery | None" = None


# ---------- AST primitives (same identifier discipline as rules.py) ----------

def _strip(node):
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _plain_identifier(node) -> str | None:
    """Name of a bare lowercase identifier; quoted or mixed-case → None.

    The single ruler used for column names and INSERT column lists, so a quoted
    or upper-case variant of a whitelisted column can never be mistaken for it.
    """
    if not isinstance(node, exp.Identifier) or node.quoted:
        return None
    name = node.this
    return name if name == name.lower() else None


def _col(node) -> str | None:
    if not isinstance(node, exp.Column):
        return None
    # Table-qualified columns (wallets.message) are unmodeled; exclude them too.
    if any(v for k, v in node.args.items() if k != "this"):
        return None
    return _plain_identifier(node.this)


def _is_int(node) -> bool:
    return isinstance(node, exp.Literal) and node.is_int


def _plain_table_name(node) -> str | None:
    """Bare lowercase table name, else None.

    Blocks three whitelist bypasses inside subquery FROM clauses: schema
    qualification (``evil.users`` — taking only the last segment would misread it
    as the whitelisted table), quoted identifiers (``"USERS"`` — a different table
    in Postgres), and any alias/ONLY modifier.
    """
    if not isinstance(node, exp.Table):
        return None
    if any(v for k, v in node.args.items() if k != "this"):
        return None
    ident = node.this
    if not isinstance(ident, exp.Identifier) or ident.quoted:
        return None
    name = ident.this
    return name.lower() if name == name.lower() else None


def _from_table(sel) -> str | None:
    # sqlglot 30.x stores the Select FROM under "from_" (older versions "from");
    # accept both. Resolve via _plain_table_name, not .name: a subquery's
    # `FROM evil.users` reusing only the last segment would let an attacker point
    # the lookup at a same-named table in a schema they control.
    frm = sel.args.get("from_") or sel.args.get("from")
    return _plain_table_name(frm.this) if frm is not None else None


def _flatten_and(cond) -> list:
    cond = _strip(cond)
    if isinstance(cond, exp.And):
        return _flatten_and(cond.this) + _flatten_and(cond.expression)
    return [cond]


def _select_has_extra_args(sel, allowed: set) -> bool:
    """A subquery's Select goes through the same arg whitelist as a statement.

    A blacklist here fails open just like at statement level: ``OFFSET 3`` (points
    the lookup at a different row than the email match), ``FOR UPDATE SKIP LOCKED``
    (makes the matched row concurrency-dependent), ``HAVING`` / ``WINDOW`` are all
    absent from any blacklist yet would still pass template matching.
    """
    return bool([k for k, v in sel.args.items() if v and k not in allowed])


def _set_items(stmt) -> dict | None:
    """UPDATE SET clause → {column: value_ast}; non-``col = expr`` shape → None."""
    items = {}
    for e in stmt.expressions:
        if not isinstance(e, exp.EQ):
            return None
        col = _col(e.this)
        if col is None:
            return None  # quoted / mixed-case column is a different column to Postgres
        items[col] = _strip(e.expression)
    return items


# ---------- value-shape helpers ----------

def _is_identity_subquery(node, ctx: MatchCtx) -> bool:
    """(SELECT <id_col> FROM <table> WHERE <email_col> = LOWER('<str>') AND <k>=<int> ...)

    The named identity value shape from the policy, generalized: table, id column,
    email column, and the zero-or-more required integer equality filters all come
    from ctx.identity. If the policy defines no identity shape this returns False,
    so userref matchers degrade to int-only rather than crashing.
    """
    ident = ctx.identity
    if ident is None:
        return False
    node = _strip(node)
    if not isinstance(node, exp.Subquery) or not isinstance(node.this, exp.Select):
        return False
    if any(v for k, v in node.args.items() if k != "this"):
        return False  # alias etc. on the Subquery is unmodeled
    sel = node.this
    if _select_has_extra_args(sel, {"expressions", "from_", "from", "where"}):
        return False
    if len(sel.expressions) != 1 or _col(sel.expressions[0]) != ident.id_column:
        return False
    if _from_table(sel) != ident.table:
        return False
    where = sel.args.get("where")
    if not where:
        return False
    conds = _flatten_and(where.this)
    if len(conds) != 1 + len(ident.extra_eq):
        return False
    email_ok = False
    extra_seen: set[str] = set()
    for c in conds:
        c = _strip(c)
        if not isinstance(c, exp.EQ):
            return False
        left_col = _col(c.this)
        right = _strip(c.expression)
        if left_col == ident.email_column and isinstance(right, exp.Lower):
            inner = right.this
            if isinstance(inner, exp.Literal) and inner.is_string:
                email_ok = True
        elif left_col in ident.extra_eq and _is_int(right) and right.this == str(ident.extra_eq[left_col]):
            extra_seen.add(left_col)
        else:
            return False  # any unmodeled filter → fail closed
    return email_ok and extra_seen == set(ident.extra_eq)


def _is_user_ref(node, ctx: MatchCtx) -> bool:
    """A user reference: an integer literal or the identity subquery."""
    node = _strip(node)
    return _is_int(node) or _is_identity_subquery(node, ctx)


def _is_latest_pkg_subquery(node, table: str, u_sql: str, ctx: MatchCtx) -> bool:
    """(SELECT id FROM <table> WHERE user_id = <U> ORDER BY period_start DESC LIMIT 1)

    ``u_sql`` is the canonical SQL of the outer user reference; the inner user_id
    must be the *same* reference, so the subquery cannot silently target a
    different user than the outer WHERE.
    """
    node = _strip(node)
    if not isinstance(node, exp.Subquery) or not isinstance(node.this, exp.Select):
        return False
    if any(v for k, v in node.args.items() if k != "this"):
        return False
    sel = node.this
    if _select_has_extra_args(sel, {"expressions", "from_", "from", "where", "order", "limit"}):
        return False
    if len(sel.expressions) != 1 or _col(sel.expressions[0]) != "id":
        return False
    if _from_table(sel) != table:
        return False
    where = sel.args.get("where")
    if not where:
        return False
    wc = _strip(where.this)
    if not (isinstance(wc, exp.EQ) and _col(wc.this) == "user_id"):
        return False
    inner_u = _strip(wc.expression)
    if not _is_user_ref(inner_u, ctx) or inner_u.sql(dialect="postgres").lower() != u_sql:
        return False
    order = sel.args.get("order")
    if not order or len(order.expressions) != 1:
        return False
    o = order.expressions[0]
    if not (isinstance(o, exp.Ordered) and _col(o.this) == "period_start" and o.args.get("desc")):
        return False
    limit = sel.args.get("limit")
    return bool(limit and _is_int(limit.expression) and limit.expression.this == "1")


# ---------- built-in WHERE matchers: (cond_ast, ctx) -> bool ----------

def _eq_int(cond, col: str) -> bool:
    cond = _strip(cond)
    return (isinstance(cond, exp.EQ) and _col(cond.this) == col
            and _is_int(_strip(cond.expression)))


def _in_ints(cond, col: str) -> bool:
    cond = _strip(cond)
    return (isinstance(cond, exp.In) and _col(cond.this) == col
            and len(cond.expressions) >= 1
            and all(_is_int(_strip(e)) for e in cond.expressions))


def where_id_eq_or_in_ints(cond, ctx: MatchCtx) -> bool:
    return _eq_int(cond, "id") or _in_ints(cond, "id")


def where_id_or_user_id_eq_int(cond, ctx: MatchCtx) -> bool:
    return _eq_int(cond, "id") or _eq_int(cond, "user_id")


def where_user_id_eq_int(cond, ctx: MatchCtx) -> bool:
    return _eq_int(cond, "user_id")


def where_user_id_eq_userref(cond, ctx: MatchCtx) -> bool:
    cond = _strip(cond)
    return (isinstance(cond, exp.EQ) and _col(cond.this) == "user_id"
            and _is_user_ref(cond.expression, ctx))


def where_latest_pkg_and_user(cond, ctx: MatchCtx) -> bool:
    conds = _flatten_and(cond)
    if len(conds) != 2:
        return False
    id_eq = uid_eq = None
    for c in conds:
        c = _strip(c)
        if isinstance(c, exp.EQ):
            if _col(c.this) == "id":
                id_eq = c
            elif _col(c.this) == "user_id":
                uid_eq = c
    if id_eq is None or uid_eq is None:
        return False
    u = _strip(uid_eq.expression)
    if not _is_user_ref(u, ctx):
        return False
    u_sql = u.sql(dialect="postgres").lower()
    return _is_latest_pkg_subquery(id_eq.expression, ctx.table, u_sql, ctx)


# ---------- built-in SET value matchers: (value_ast, ctx) -> bool ----------

def set_self_increment_int(value, ctx: MatchCtx) -> bool:
    """<col> = <col> + <int>  OR  <col> = <col> + <int>/<int>  (col from ctx)."""
    value = _strip(value)
    if not (isinstance(value, exp.Add) and _col(value.this) == ctx.column):
        return False
    rhs = _strip(value.expression)
    if _is_int(rhs):
        return True
    return (isinstance(rhs, exp.Div) and _is_int(_strip(rhs.this))
            and _is_int(_strip(rhs.expression)))


def set_literal_zero(value, ctx: MatchCtx) -> bool:
    value = _strip(value)
    return _is_int(value) and value.this == "0"


# ---------- registry ----------

Matcher = Callable[[exp.Expression, MatchCtx], bool]

MATCHERS: dict[str, Matcher] = {
    "id_eq_or_in_ints": where_id_eq_or_in_ints,
    "id_or_user_id_eq_int": where_id_or_user_id_eq_int,
    "user_id_eq_int": where_user_id_eq_int,
    "user_id_eq_userref": where_user_id_eq_userref,
    "latest_pkg_and_user": where_latest_pkg_and_user,
    "self_increment_int": set_self_increment_int,
    "literal_zero": set_literal_zero,
}


def register_matcher(name: str, fn: Matcher) -> None:
    """Register (or override) a matcher. config.load_policy validates policy
    matcher names against MATCHERS, so register before loading a policy that
    references a custom matcher."""
    MATCHERS[name] = fn


# ---------- per-template matching ----------

def _match_update(t, stmt, ctx: MatchCtx) -> tuple[bool, str]:
    sets = _set_items(stmt)
    if sets is None:
        return False, "SET clause shape unparseable"
    allowed = set(t.set.subset_of) if t.set else set()
    if not set(sets) <= allowed:
        return False, "SET columns outside subset_of"
    if t.set:
        # A column listed under constraints is REQUIRED: it must be present in SET
        # AND its value must satisfy the matcher. This is why an update touching
        # only a free-form column (e.g. updated_at) must NOT match a template whose
        # constrained column (e.g. diamond) is absent.
        for col, cc in t.set.constraints.items():
            if col not in sets:
                return False, f"required column {col} missing from SET"
            if not MATCHERS[cc.matcher](sets[col], replace(ctx, column=col)):
                return False, f"column {col} fails matcher {cc.matcher}"
    where = stmt.args.get("where")
    if where is None:
        return False, "UPDATE without WHERE"
    if not MATCHERS[t.where.matcher](where.this, ctx):
        return False, f"WHERE fails matcher {t.where.matcher}"
    return True, "ok"


def _match_insert(t, stmt, ctx: MatchCtx) -> tuple[bool, str]:
    sch = stmt.this
    if not isinstance(sch, exp.Schema):
        return False, "INSERT needs an explicit column list"
    if not isinstance(stmt.expression, exp.Values):
        return False, "INSERT must be VALUES form"
    names = [_plain_identifier(c.this) if isinstance(c, exp.Column) else _plain_identifier(c)
             for c in sch.expressions]
    if any(n is None for n in names):
        return False, "INSERT column list has quoted or mixed-case identifiers"
    if set(names) != set(t.columns.equals):
        return False, "INSERT column set does not equal template columns"
    return True, "ok"


def match_statement(policy: "Policy", db: str, table: str, stmt) -> tuple[str | None, str]:
    """Try every template for (db, table) of the statement's kind; return
    (template_id, "ok") on first match, else (None, reason). All identifier
    normalization applies inside the matchers, so a quoted/qualified object never
    matches. The MatchCtx (with the resolved identity subquery) is built here."""
    identity = policy.value_shapes.identity_subquery if policy.value_shapes else None
    if isinstance(stmt, exp.Update):
        kind = "update"
    elif isinstance(stmt, exp.Insert):
        kind = "insert"
    else:
        return None, "statement is neither UPDATE nor INSERT"

    candidates = [t for t in policy.templates_for(db, table) if t.statement == kind]
    if not candidates:
        return None, f"no {kind} template for table {table}"

    ctx = MatchCtx(policy=policy, db=db, table=table, identity=identity)
    reason = f"no {kind} template matched for table {table}"
    for t in candidates:
        ok, r = _match_update(t, stmt, ctx) if kind == "update" else _match_insert(t, stmt, ctx)
        if ok:
            return t.id, "ok"
        reason = f"{t.id}: {r}"
    return None, reason
