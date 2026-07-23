"""sqlglot (postgres dialect) AST rule engine: hard rules + template-shape dispatch.

Three-state semantics:
- rejected: a hard-rule violation (parse failure / over max_statements / not an
  UPDATE·INSERT / UPDATE without WHERE / tautological WHERE / unmodeled clause /
  non-scalar INSERT VALUES). No ticket is created. Human approval CANNOT lift it.
- auto: every statement matched a whitelist template (still subject to the later
  row-count gate + precheck before it truly auto-executes).
- needs_human_review: off-whitelist table or a shape that fits no template. A ticket
  is created and parked for a human to release.

Hard rules live here; the concrete template shapes live in `template.py` and are
reached through `template.match_statement`. Both halves share the same identifier
normalization discipline (§6): a quoted / schema-qualified / aliased object can never
satisfy a whitelist or a matcher.
"""
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from .config import Policy
from . import template


@dataclass
class StatementVerdict:
    index: int              # 1-based position in the batch
    template: str | None    # matched template id, else None
    reason: str


@dataclass
class RuleResult:
    decision: str           # "auto" | "needs_human_review" | "rejected"
    reasons: list[str]
    statements: list[StatementVerdict] = field(default_factory=list)


# ---------- AST helpers ----------

def _strip(node):
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _plain_identifier(node) -> str | None:
    """Name of a bare lowercase identifier; quoted, case-variant, or otherwise
    decorated identifiers all return None.

    In Postgres "Diamond" and diamond are different columns; lower-casing before
    comparing against a template's column set would let an off-template column pass
    as an in-template one. Table names (_plain_table_name), column names, and INSERT
    column lists must all be held to the same ruler.
    """
    if not isinstance(node, exp.Identifier) or node.quoted:
        return None
    name = node.this
    return name if name == name.lower() else None


def _col(node) -> str | None:
    if not isinstance(node, exp.Column):
        return None
    # A table-qualified column (wallets.message) is not modeled; exclude it too.
    if any(v for k, v in node.args.items() if k != "this"):
        return None
    return _plain_identifier(node.this)


def _pg_column_name(node) -> str | None:
    """The Postgres-canonical name of a simple unqualified column: a bare identifier folds
    to lowercase, a quoted identifier is taken verbatim (so `id` and `"id"` both resolve to
    `id`, but `"ID"` stays `ID`). Unlike _col this deliberately ACCEPTS quoted identifiers --
    it exists only so self-equality tautology detection can see that `WHERE id = "id"`
    targets the same column. It is never used for whitelist/template matching, where a
    quoted identifier must stay off-list (§6)."""
    node = _strip(node)
    if not isinstance(node, exp.Column):
        return None
    if any(v for k, v in node.args.items() if k != "this"):
        return None  # qualified (wallets.id) -- not a simple column reference
    ident = node.this
    if not isinstance(ident, exp.Identifier):
        return None
    return ident.this if ident.quoted else ident.this.lower()


_CMP_OPS = {
    exp.EQ: lambda a, b: a == b, exp.NEQ: lambda a, b: a != b,
    exp.GT: lambda a, b: a > b, exp.GTE: lambda a, b: a >= b,
    exp.LT: lambda a, b: a < b, exp.LTE: lambda a, b: a <= b,
}


def _lit_value(node):
    """literal -> ('n', float), ('s', str) or ('b', bool); non-decidable returns None.

    Booleans are folded too: without them a constant-true predicate like `true = true`
    (a whole-table UPDATE in Postgres) is a Boolean=Boolean comparison that neither the
    col=col branch nor a numeric/string literal fold can see -> it would slip past the
    tautology hard rule and be approvable into a whole-table mutation. `false = false`
    and `true <> false` are the same shape.
    """
    node = _strip(node)
    # A cast of a decidable value is still that value for comparison folding:
    # `1 = 1::int` evaluates to TRUE for every row (a whole-table UPDATE), and a typecast
    # hides every two-literal tautology from the fold (`2::int > 1`, `'a'::text = 'a'`,
    # `1 <> 2::int`). _strip only unwraps Paren, so a Cast(Literal) operand would return
    # None here and _eval_cmp would bail -- the comparison is never evaluated, so the
    # tautology grades needs_human_review (approvable -> executed) instead of the mandated
    # hard reject. Unwrap the Cast (nested or wrapped in a Paren) down to the value it casts.
    while isinstance(node, exp.Cast):
        node = _strip(node.this)
    if isinstance(node, exp.Boolean):
        return ("b", bool(node.this))
    if not isinstance(node, exp.Literal):
        return None
    if node.is_string:
        return ("s", node.this)
    try:
        return ("n", float(node.this))
    except (TypeError, ValueError):
        return None


def _eval_cmp(cond):
    """A comparison whose both sides are literals -> evaluate to True/False;
    returns None when it cannot be evaluated statically."""
    fn = _CMP_OPS.get(type(cond))
    if fn is None:
        return None
    lv, rv = _lit_value(cond.this), _lit_value(cond.expression)
    if lv is None or rv is None or lv[0] != rv[0]:
        return None
    return fn(lv[1], rv[1])


def _self_equal(lhs, rhs) -> bool:
    """Whether two (already _strip-ped) operands are the same value for every row -- the
    core of self-comparison tautologies, shared by the `=` / `IS NOT DISTINCT FROM`
    tautology branches and the `<>` / `IS DISTINCT FROM` contradiction branches so no
    wrapping (NOT, null-safe) lets a whole-table predicate through. Three shapes:

    - bare column self-equality: `id = id` (`_col` resolves both to the same bare name);
    - quoted / case-variant self-equality: `id = "id"` -- in Postgres the quoted "id" *is*
      column id, but `_col` holds quoted identifiers off the whitelist (returns None) and the
      structural check below also fails (quoted Identifier != unquoted), so resolve both to
      the Postgres-canonical column name and compare (`id = "ID"` correctly stays non-equal);
    - any structurally identical deterministic expression: `coalesce(user_id,-1) =
      coalesce(user_id,-1)` -- not bare columns, but sqlglot's structural `__eq__` folds them
      (the COALESCE form is even NULL-inclusive).
    """
    lc, rc = _col(lhs), _col(rhs)
    if lc is not None and lc == rc:
        return True
    ln, rn = _pg_column_name(lhs), _pg_column_name(rhs)
    if ln is not None and ln == rn:
        return True
    return lhs == rhs


def _is_tautology(cond) -> bool:
    """Tautological-WHERE detection (a hard rule: a tautology means rejected).

    Deliberately recognizes MANY tautology shapes, not just `1=1`: boolean true,
    `col = col` self-equality, any comparison between two literals, `NOT <contradiction>`,
    `AND` (both sides true), `OR` (either side true), `literal IN (... including that literal)`.
    The approval-bypass lane executes needs_human_review statements; if a tautological
    WHERE were only graded needs_human_review (instead of rejected) it could be approved
    into a whole-table mutation (user_id = user_id matches every row). A miss here is a
    fail-open, so cover as much as possible; the precheck's approved_max_rows hard ceiling
    is the second line of defense that catches the effect.
    """
    cond = _strip(cond)
    if isinstance(cond, exp.Boolean):
        return bool(cond.this)
    if isinstance(cond, exp.Not):
        return _is_contradiction(cond.this)
    if isinstance(cond, exp.Or):
        return _is_tautology(cond.this) or _is_tautology(cond.expression)
    if isinstance(cond, exp.And):
        return _is_tautology(cond.this) and _is_tautology(cond.expression)
    # `=` and its null-safe twin `IS NOT DISTINCT FROM` (exp.NullSafeEQ) are both whole-table
    # tautologies when the two operands are the same value every row; the null-safe form even
    # matches NULL rows. Only self-equality returns here -- a non-self `=` falls through to the
    # two-literal fold below.
    if isinstance(cond, (exp.EQ, exp.NullSafeEQ)):
        if _self_equal(_strip(cond.this), _strip(cond.expression)):
            return True
    ev = _eval_cmp(cond)
    if ev is not None:
        return ev
    if isinstance(cond, exp.In) and cond.expressions:
        v = _lit_value(cond.this)
        if v is not None and any(_lit_value(e) == v for e in cond.expressions):
            return True  # <lit> IN (... including that lit ...)
    return False


def _is_contradiction(cond) -> bool:
    """Contradiction detection (for NOT): false literal, a false literal comparison,
    or NOT <tautology>."""
    cond = _strip(cond)
    if isinstance(cond, exp.Boolean):
        return not bool(cond.this)
    if isinstance(cond, exp.Not):
        return _is_tautology(cond.this)
    # Self-inequality: `user_id <> user_id` and its null-safe twin `id IS DISTINCT FROM id`
    # (exp.NullSafeNEQ) are false for every row, so the NOT-wrapped forms (`NOT user_id <> user_id`,
    # `NOT id IS DISTINCT FROM id`) are whole-table tautologies. Same self-comparison test as the
    # EQ branch, so no bare/quoted/wrapped form of self-inequality slips past under a NOT.
    if isinstance(cond, (exp.NEQ, exp.NullSafeNEQ)):
        if _self_equal(_strip(cond.this), _strip(cond.expression)):
            return True
    ev = _eval_cmp(cond)
    if ev is not None:
        return not ev
    return False


def _is_scalar_value(node) -> bool:
    """Whether an INSERT VALUES value is a "static single scalar" -- accept only
    whitelisted shapes, otherwise return False.

    `VALUES (generate_series(1, 1000000), ...)` is one tuple (so a tuple-counting
    row-count gate sees 1 and passes the limit), but a set-returning function expands
    at execution time into arbitrarily many rows that the row-count gate cannot see --
    even the `auto` lane could insert a million rows without approval. So VALUES values
    go through a whitelist: literal / NULL / boolean / INTERVAL / no-arg time functions
    like NOW() / and the arithmetic and casts of those. Anything containing an
    `Anonymous` (a named function such as generate_series), a subquery, or a column
    reference -> not a static scalar -> the whole INSERT is rejected. The NOW(),
    NOW() + INTERVAL, and literals used by the example INSERT templates all sit inside
    the whitelist.
    """
    node = _strip(node)
    _SCALAR_ROOT = (
        exp.Literal, exp.Null, exp.Boolean, exp.Interval,
        exp.CurrentTimestamp, exp.CurrentDate,
        exp.Neg, exp.Cast, exp.Paren, exp.Add, exp.Sub, exp.Mul, exp.Div,
    )
    if not isinstance(node, _SCALAR_ROOT):
        return False  # Anonymous (SRF), Subquery, Column, unknown -> impact not statically bounded
    # Walk the WHOLE subtree: an SRF (generate_series -> ExplodingGenerateSeries, an
    # exp.Func subclass) can hang off any arg of an Interval/NOW(), so checking a single
    # child would miss it. The subtree walk does not depend on which arg it hangs from.
    _SAFE_FUNC = (exp.CurrentTimestamp, exp.CurrentDate, exp.Cast)
    for n in node.walk():
        if isinstance(n, (exp.Anonymous, exp.Subquery, exp.Select, exp.Column)):
            return False
        if isinstance(n, exp.Func) and not isinstance(n, _SAFE_FUNC):
            return False
    return True


def _insert_values_all_scalar(stmt) -> bool:
    """Every value of every tuple in an INSERT ... VALUES must be a static scalar."""
    values = stmt.expression
    if not isinstance(values, exp.Values):
        return True  # non-VALUES is handled by a different hard rule
    for tup in values.expressions:
        exprs = tup.expressions if isinstance(tup, exp.Tuple) else [tup]
        if not all(_is_scalar_value(v) for v in exprs):
            return False
    return True


def _set_values_have_unsafe_value(stmt) -> bool:
    """Whether any UPDATE SET value hides a subquery / SELECT or a non-static function
    call anywhere in its subtree.

    The clause whitelist admits {this, expressions, where}, so a SET value can be any
    expression, and self-increment templates legitimately reference the target column
    (`diamond = diamond + 5`) -- a bare column reference cannot be banned here the way it
    is for INSERT VALUES. Two other shapes are still out of bounds, and both execute the
    moment Postgres evaluates the SET value:

    - A *subquery* in a SET value: `SET source = (SELECT x FROM evil.secrets)` reads a
      non-whitelisted, schema-qualified table and persists it into a whitelisted column --
      an arbitrary cross-schema read/exfiltration primitive.
    - A *function call* in a SET value: `SET status = pg_sleep(60)` is an unbounded
      connection-holding DoS; `SET source = setval('accounts_id_seq', 1, false)::text` and
      `nextval(...)` mutate a sequence object -- a persistent write to a relation in NO
      whitelist (a later serial INSERT then reuses ids -> PK collisions); and a VOLATILE
      PL/pgSQL function invoked in a SET expression runs its body, so `SET status = evil_fn()`
      executes arbitrary INSERT/UPDATE/DELETE.

    The precheck rebuilds its COUNT from the table + WHERE nodes ONLY -- it never invokes
    the SET value -- so it is structurally blind to what a SET-value subquery or function
    touches and the approved_max_rows ceiling never engages. Reject as a hard rule (§6: no
    subquery / SRF in a value subtree), out of the approval bypass's reach -- the same
    defense INSERT VALUES already has via _is_scalar_value. Only static scalar building
    blocks pass: literals, the target column (self-increment), arithmetic, casts, intervals,
    and the no-arg time functions NOW()/CURRENT_DATE the example templates' free-form
    columns use. Anything else -- Anonymous (pg_sleep/setval/nextval), a volatile builtin
    like version(), a CASE hiding one of those -- is an exp.Func not on the safe list and is
    rejected. Only the SET values (stmt.expressions) are walked, never the WHERE, whose
    identity/latest subqueries are modeled and matched.
    """
    _SAFE_FUNC = (exp.CurrentTimestamp, exp.CurrentDate, exp.Cast)
    for e in stmt.expressions:
        value = e.expression if isinstance(e, exp.EQ) else e
        for n in value.walk():
            if isinstance(n, (exp.Subquery, exp.Select)):
                return True
            # exp.Func covers Anonymous (named SRF/side-effect calls) too; the safe list
            # mirrors _is_scalar_value so the free-form NOW()/CURRENT_DATE/cast columns the
            # example UPDATE templates use still pass, while every other call is rejected.
            if isinstance(n, exp.Func) and not isinstance(n, _SAFE_FUNC):
                return True
    return False


def _plain_table_name(node) -> str | None:
    """Return a table name that is safe to compare against the whitelist; any shape
    other than a "bare lowercase table name" returns None.

    Blocks three whitelist-bypass classes:
    - schema-qualified (`evil.accounts`) -- taking only the last segment would misread
      it as a whitelisted table
    - quoted identifier (`"WALLETS"`) -- Postgres treats it as a different table, and
      lower-casing would misread it
    - aliased -- an alias makes the later WHERE / precheck table reference not line up
    """
    if not isinstance(node, exp.Table):
        return None
    # Same whitelist thinking as _ALLOWED_ARGS: on a Table only a bare identifier is
    # accepted; any db/catalog/alias/only decoration returns None (-> off-whitelist ->
    # human review).
    if any(v for k, v in node.args.items() if k != "this"):
        return None
    ident = node.this
    if not isinstance(ident, exp.Identifier) or ident.quoted:
        return None
    name = ident.this
    return name.lower() if name == name.lower() else None


def _target_table(stmt) -> str | None:
    if isinstance(stmt, exp.Update):
        return _plain_table_name(stmt.this)
    if isinstance(stmt, exp.Insert):
        sch = stmt.this
        if isinstance(sch, exp.Schema):
            return _plain_table_name(sch.this)
        return _plain_table_name(sch)
    return None


# This engine models only these clauses; any other populated arg is treated as an
# unknown effect and rejected.
#
# Deliberately a WHITELIST rather than a blacklist: a blacklist that misses one key is
# a silent fail-open, and sqlglot's arg keys get renamed across versions (30.x renamed
# from/with to from_/with_, breaking an old blacklist), while new syntax keeps arriving.
# The whitelist makes unknown clauses fail-closed -- they are merely stopped and sent to
# a human, not let through. The actual attack surface blocked here: CTE (a WITH body can
# hide a DELETE bound by no hard rule), UPDATE ... FROM (a joined-in table escapes the
# whitelist and the precheck), RETURNING, and ON CONFLICT DO UPDATE (a rewrite path
# bound by no template).
_ALLOWED_ARGS = {
    exp.Update: {"this", "expressions", "where"},
    exp.Insert: {"this", "expression"},
}


def _forbidden_clause(stmt) -> str | None:
    allowed = _ALLOWED_ARGS[type(stmt)]
    extra = sorted(k for k, v in stmt.args.items() if v and k not in allowed)
    if extra:
        return f"contains unmodeled clause: {','.join(extra)}"
    return None


# ---------- entry points ----------

def parse_statements(sql: str) -> list:
    """Parse and drop empty statements. The precheck MUST use this same function to
    obtain its statement list, otherwise the two sides' indexes drift apart (e.g. a
    leading `;`), silently defeating the "precheck vs engine estimate" gate."""
    return [s for s in sqlglot.parse(sql, read="postgres") if s is not None]


def evaluate(policy: Policy, db: str, sql: str) -> RuleResult:
    if db not in policy.databases_dict():
        available = ",".join(policy.databases_dict())
        return RuleResult("rejected", [f"unknown db: {db} (available: {available})"])
    try:
        stmts = parse_statements(sql)
    except sqlglot.errors.SqlglotError as e:
        # SqlglotError, not ParseError: a TokenError (an unbalanced quote, e.g. an email
        # containing an apostrophe like o'brien@x.com) is not a ParseError subclass;
        # catching only the latter would let the exception escape the three-state contract.
        return RuleResult("rejected", [f"SQL parse failed: {e}"])
    max_statements = policy.limits.max_statements
    if not 1 <= len(stmts) <= max_statements:
        return RuleResult("rejected", [f"statement count {len(stmts)} out of range 1..{max_statements}"])

    whitelist = policy.whitelist(db)
    verdicts: list[StatementVerdict] = []
    reject_reasons: list[str] = []
    review_reasons: list[str] = []

    for i, stmt in enumerate(stmts, 1):
        if not isinstance(stmt, (exp.Update, exp.Insert)):
            reject_reasons.append(f"stmt {i}: statement type not allowed (UPDATE/INSERT only)")
            verdicts.append(StatementVerdict(i, None, "type not allowed"))
            continue
        forbidden = _forbidden_clause(stmt)
        if forbidden:
            reject_reasons.append(f"stmt {i}: {forbidden}")
            verdicts.append(StatementVerdict(i, None, forbidden))
            continue
        # Hard rule: an INSERT must be the VALUES form. The row count of an
        # INSERT ... SELECT depends on how many rows the SELECT returns; it cannot be
        # estimated statically from the statement, nor does it fit any template (the
        # INSERT templates are all VALUES) -- classed as uncontrollable, rejected (no
        # ticket). This is a hard rule the approval bypass cannot reach; to run it, go
        # through the ticketing UI by hand.
        if isinstance(stmt, exp.Insert) and not isinstance(stmt.expression, exp.Values):
            reject_reasons.append(f"stmt {i}: INSERT is not the VALUES form (row count not statically estimable, e.g. INSERT...SELECT)")
            verdicts.append(StatementVerdict(i, None, "INSERT not VALUES"))
            continue
        # Hard rule: INSERT VALUES values must be static scalars. A single tuple holding
        # a set-returning function (generate_series etc.) expands at execution time into
        # arbitrarily many rows the row-count gate cannot measure -> impact unbounded ->
        # rejected.
        if isinstance(stmt, exp.Insert) and not _insert_values_all_scalar(stmt):
            reject_reasons.append(f"stmt {i}: INSERT VALUES contains a non-static-scalar value (e.g. a set-returning function/subquery); impact unbounded")
            verdicts.append(StatementVerdict(i, None, "INSERT VALUES not scalar"))
            continue
        if isinstance(stmt, exp.Update):
            where = stmt.args.get("where")
            if where is None:
                reject_reasons.append(f"stmt {i}: UPDATE has no WHERE")
                verdicts.append(StatementVerdict(i, None, "no WHERE"))
                continue
            if _is_tautology(where.this):
                reject_reasons.append(f"stmt {i}: WHERE is tautological")
                verdicts.append(StatementVerdict(i, None, "tautological WHERE"))
                continue
            # Hard rule: a subquery OR a function call in a SET value (e.g.
            # SET source = (SELECT x FROM evil.secrets), SET status = pg_sleep(60),
            # SET source = setval('accounts_id_seq',1,false)::text) reads an
            # unmodeled/schema-qualified table or runs a volatile/side-effecting function
            # -- a cross-schema read/exfiltration, an unbounded DoS, or a sequence/relation
            # mutation that the precheck's table+WHERE COUNT (which never evaluates the SET
            # value) cannot see. Reject, out of the approval bypass's reach.
            if _set_values_have_unsafe_value(stmt):
                reject_reasons.append(f"stmt {i}: UPDATE SET value contains a subquery or function call (unmodeled read/side-effect; precheck cannot measure its impact)")
                verdicts.append(StatementVerdict(i, None, "SET value subquery or function"))
                continue
        table = _target_table(stmt)
        if table not in whitelist:
            review_reasons.append(f"stmt {i}: table {table} not in whitelist")
            verdicts.append(StatementVerdict(i, None, f"table {table} not in whitelist"))
            continue
        tid, reason = template.match_statement(policy, db, table, stmt)
        if tid is None:
            review_reasons.append(f"stmt {i}: {reason}")
        verdicts.append(StatementVerdict(i, tid, reason))

    if reject_reasons:
        return RuleResult("rejected", reject_reasons, verdicts)
    if review_reasons:
        return RuleResult("needs_human_review", review_reasons, verdicts)
    return RuleResult("auto", ["all statements matched a whitelist template"], verdicts)
