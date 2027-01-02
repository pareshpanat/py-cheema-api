# Audit events

Keep a record of who did what: refunds issued, roles changed, data exported. Each event has an
action, the user, a target, an outcome and details. Pass `request=req` to add the client's IP, the
method and the path. The request ID and trace ID are filled in when `RequestIDMiddleware` or logging
(`log_format=`) is on. Standard library only.

```python
from cheema import Cheema, Depends, Request, jwt_auth, require_roles

app = Cheema()
auth = jwt_auth(secret=SECRET)


@app.post("/orders/{order_id}/refund")
async def refund(order_id: int, req: Request, me=Depends(require_roles("staff", user=auth))):
    ...
    app.audit("order.refunded", target=order_id, details={"amount": 25}, request=req)
    return {"ok": True}
```

`app.audit` is made the first time you use it and keeps the last 1,000 events in memory and
writes each one to the `cheema.events` logger. The user defaults to the one the last role or
scope check let through, so `actor=` is only needed for something else.

## Recording every call of a function

```python
@app.post("/orders/{order_id}/refund")
@app.audit.audited("order.refunded", target="order_id")
async def refund(order_id: int, req: Request, me=Depends(require_roles("staff", user=auth))):
    ...
```

A call that returns records `success`. One that raises records `failure`, or `denied` for a 401 or
403, with the error in the details, and the error is raised as usual. `target` is a parameter name
or a function of the call's arguments, and `details=` can add more from them. A call that is
stopped, such as by `request_timeout`, is recorded as `failure`. It works on plain functions too;
there the target is empty when the call leaves that argument out.

## Where events go

```python
from cheema import AuditLog, LoggingAuditSink, SQLiteAuditSink

app.use_audit(AuditLog([SQLiteAuditSink("audit.db"), LoggingAuditSink()]))
```

| Store | Searchable | Notes |
| --- | --- | --- |
| `MemoryAuditSink(keep=1000)` | yes | The newest events in this process. |
| `LoggingAuditSink()` | no | One `audit` event per record on `cheema.events`, so it reaches your log pipeline. |
| `JSONLinesAuditSink("audit.jsonl")` | no | One JSON object per line, appended. |
| `SQLiteAuditSink("audit.db")` | yes | A table that outlives restarts. `prune(days=90)` removes old rows. |

A store is any object with `write(event)`, and searchable ones also have `query(...)`. A store
that fails is logged as `audit.sink_failed` and the others still get the event, so an audit
problem never changes a response. Writes happen during the request, so keep a store fast.

## Secrets in details

Keys that look like passwords, tokens, secrets or keys are replaced with `******`. Add more
words with `AuditLog(mask=("ssn", "iban"))`.

## Searching

```python
app.audit.query(action="order.*", actor="ana", outcome="denied", since="2026-12-01T00:00:00Z", limit=50)
```

Results come newest first from the first searchable store. With the actuator, the same search is
`GET /actuator/auditevents?action=order.*&outcome=denied&limit=50`, and the admin dashboard has
an Audit tab. That endpoint needs the actuator's `auth` and can't be made public.

## Tamper-evident log

`AuditLog(chain=True)` (or `app.use_audit(chain=True)`) chains each event to the one before it:
`details["_chain"]` holds its `seq`, the previous event's hash and its own hash.
`app.audit.verify()` checks the newest events of the first sink that outlives a restart, or else of
the one in memory, and returns the problems it finds (an edited, removed or reordered event);
`cheema.audit.verify_audit_chain(events, key=...)` checks events you read back yourself, such as
lines from a `JSONLinesAuditSink` file. Pass `chain_key=` (a secret from the environment) to use
HMAC-SHA256, so someone who can edit the store can't recompute the chain. See [Production mode and
security helpers](production.md).
