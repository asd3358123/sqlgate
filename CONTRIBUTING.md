# Contributing to sqlgate

Thanks for helping. sqlgate is a security tool, so the bar is correctness over features.

## Setup

```bash
pip install -e ".[dev]"
pytest -q
```

Optional real-backend integration tests need Docker + the postgres extra — see
[`tests/integration/README.md`](tests/integration/README.md).

## The one rule that matters

**The gate must fail closed.** Every check is a whitelist: unknown clauses, unknown
identifiers, unmodeled value shapes, and anything the parser normalizes away must land on
`needs_human_review` or `rejected`, never `auto`. When in doubt, reject.

If you touch `rules.py` or `template.py`, you are changing the security boundary. A change
there is only complete with:

1. a regression test in `tests/test_rules.py` pinning the exact decision for the exact SQL;
2. no weakening of any existing security expectation (a case expecting `rejected` /
   `needs_human_review` must keep expecting it);
3. the legitimate example-policy paths still deciding `auto`.

## Reporting a bypass

Found SQL that reaches `auto` (or executes under the approved lane) with an effect beyond
its template? That's a security issue — see [SECURITY.md](SECURITY.md). A good report is
the exact SQL, the policy, the decision you got, and the real Postgres effect that exceeds
the matched template.

## Style

Minimal, no speculative abstraction, Python 3.10+ unions (`str | None`). Comments explain
*why* (especially the attack a check defends against), not *what*. Match the surrounding
code.
