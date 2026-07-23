# Idempotency — the layer-5 ledger and the never-retry rule

The gate decides whether a *statement* runs. It does not, on its own, stop a caller from
fetching the same work item twice and crediting it twice. That "no double-credit"
property is a caller-side concern — it depends on how you fetch work, not on the SQL —
so it lives in a small optional helper (`ledger.py`) plus one rule the pipeline enforces
for you (`execution_unknown` is terminal).

## The double-credit problem

A typical driver loop looks like:

1. fetch pending work items (rows in a spreadsheet, a queue, a "to be compensated"
   table);
2. build one `UPDATE`/`INSERT` per item;
3. submit the batch to sqlgate;
4. repeat.

If step 3 succeeds but the loop restarts before the items are marked done — a crash, a
retry, a human re-running the script "just to be sure" — step 1 re-fetches the same
items and step 3 credits them again. The gate did its job on both runs; the batches were
individually valid. The bug is in the *fetch*, and the fix is to remember what you have
already processed.

## The ledger

`Ledger` is a dependency-free JSON record of processed ids: `{id: iso_timestamp}`.
Entries older than `ttl_days` are pruned on load.

```python
from sqlgate.ledger import Ledger

led = Ledger("processed.json", ttl_days=30)

items = fetch_pending()                       # e.g. ["ord-1", "ord-2", "ord-3"]
todo = led.filter_new(i.id for i in items)    # drop anything already acked
if not todo:
    return                                    # nothing new; do NOT re-submit

result = sqlgate_submit(build_sql(todo))      # your pipeline call
if result["decision"] in ("auto_executed", "approved_executed"):
    led.ack(todo)                             # persist only what actually executed
```

API:

| method | behavior |
|---|---|
| `ack(ids) -> list[str]` | persist ids as processed; return those newly acked (input order) |
| `is_acked(id) -> bool` | has this id been processed? |
| `filter_new(ids) -> list[str]` | return the ids **not** yet acked (input order) |

The write is atomic (temp file + `os.replace`), so a crash never leaves a half-written
ledger.

### Ack only what executed

Ack after a **confirmed terminal success** (`auto_executed` / `approved_executed`), not
before submitting. If you ack first and the submit turns out `needs_human_review`, you
have marked work done that a human still has to do — and your next fetch will skip it.
The one genuinely hard case is the next section.

## The `execution_unknown` never-retry rule

Once a statement is **dispatched**, its outcome is out of sqlgate's hands. The executor
may have committed it, partially committed a multi-statement ticket, or timed out with
the work still queued. sqlgate collapses every such ambiguous outcome into one terminal
decision — `execution_unknown` — and the executors are written to **never raise after
dispatch** so this mapping cannot be bypassed by a leaked exception.

**The rule: never retry an `execution_unknown` batch automatically.** Retrying assumes
the batch did *not* run; if it actually did (or partially did), the retry double-applies
it — the exact double-credit you were trying to prevent. Instead:

- do **not** `ack` the ids (you don't know they're done) and do **not** re-submit;
- surface the ticket id and stop;
- a human confirms in the executor/backend whether the write landed, then either acks
  the ids manually or re-runs deliberately.

This is why `execute` returns `ExecOutcome(unknown=True)` instead of raising, and why the
pipeline never downgrades a post-dispatch failure to `needs_human_review`: a
"needs review" that quietly re-runs is indistinguishable from a double execution.

## Merged-batch atomicity tradeoff

sqlgate submits a batch as **one ticket**. That has a deliberate consequence: one bad
statement parks (or rejects) the **whole** batch, and one statement's post-dispatch
failure marks the **whole** batch `execution_unknown`.

- **Upside:** fewer tickets, one audit record per batch, and the all-or-nothing framing
  matches how humans reason about a compensation run ("did the batch go through?").
- **Downside:** a single malformed row blocks the good rows in its batch, and a
  partial-commit failure taints the confirmation of rows that may well have succeeded.
- **Guidance:** keep batches small enough that "re-check the whole ticket by hand" is
  cheap. If independent per-item atomicity matters more than a single audit record,
  submit one statement per batch and ledger each id individually — you trade ticket
  volume for isolation.

Whether the backend runs a batch as a single transaction (so a mid-batch failure rolls
the whole thing back) depends on the executor and instance configuration. **Do not
assume automatic rollback.** That assumption is exactly what makes `execution_unknown`
dangerous to retry.

## The "re-fetch until empty" tail pattern

Because `filter_new` drops acked ids, a correct driver naturally converges: keep
fetching and processing until a fetch yields no new items.

```python
while True:
    items = fetch_pending()
    todo = led.filter_new(i.id for i in items)
    if not todo:
        break                                 # steady state: nothing left to do
    result = sqlgate_submit(build_sql(todo))
    if result["decision"] in ("auto_executed", "approved_executed"):
        led.ack(todo)
    elif result["decision"] == "execution_unknown":
        raise SystemExit(f"execution_unknown; confirm ticket by hand, do not retry: {result}")
    else:
        # rejected / needs_human_review: handle out-of-band; don't spin on the same items
        report(result)
        break
```

The loop terminates on an empty `filter_new`, so a re-run after a clean completion does
nothing — the ids are all acked. That is the property you want: **safe to run again.**

## Multi-writer: use a shared table instead

The file ledger is per-file / per-machine. Two processes with two files both see an id
as new, so it gives **no** protection across writers or hosts. If more than one process
can credit the same work items, move the ledger into the database as a
uniquely-constrained table and let the DB arbitrate:

```sql
CREATE TABLE processed_ids (
  id          text PRIMARY KEY,
  processed_at timestamptz NOT NULL DEFAULT now()
);
-- claim in the same transaction as the write; a duplicate id raises a unique violation
INSERT INTO processed_ids (id) VALUES ('ord-1');
```

Claiming the id and performing the write in one transaction makes double-processing a
constraint violation rather than a race. That shared-store design is out of scope for
this repo — `ledger.py` is the single-writer convenience, and it says so loudly in its
own module docstring.
