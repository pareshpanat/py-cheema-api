# Retry, timeout, circuit breaker and concurrency limits

Guard calls to things that can be slow or down (another HTTP service, a database, a broker) with
four decorators, in the manner of Resilience4j and Spring Retry. Standard library only. Each works
on plain functions and `async def` functions, and on any function, not only route handlers.

```python
from cheema import Cheema, CircuitBreaker, bulkhead, retry, timeout

app = Cheema()
payments = CircuitBreaker("payments", failure_threshold=5, reset_timeout=30)

@payments                                   # stop calling it while it keeps failing
@retry(attempts=3, on=ConnectionError)      # try again on a dropped connection
@timeout(2.0)                               # give each try 2 seconds
async def charge(order_id: str) -> dict:
    ...

@bulkhead(10)                               # at most 10 reports at once
async def build_report(month: str) -> bytes:
    ...
```

Order matters. With the stack above, every try gets its own 2 seconds, the retries happen inside
the breaker, and the breaker counts one failure only after all three tries fail. Put `@retry`
outside the breaker instead if you want each try counted.

## What a route answers

The errors these raise are `HTTPError`s, so a route that lets one through answers with it:

| Error | Status | Headers | Body `detail` |
| --- | --- | --- | --- |
| `CircuitOpenError` | 503 | `Retry-After`: seconds until a trial call | `{"circuit": name, "retry_after": seconds}` |
| `BulkheadFullError` | 503 | `Retry-After: 1` | `{"bulkhead": name, "max_concurrent": n}` |
| `TimeLimitError` | 504 | | `{"seconds": s, "call": name}` |

`TimeLimitError` is also a `TimeoutError`, so `except TimeoutError` still catches it. With
`Cheema(problem_details=True)` the body is RFC 9457 problem details and the headers stay.

Your own errors can carry headers too: `raise HTTPError(429, "Slow down", headers={"Retry-After": "30"})`.
Header names and values with line breaks are dropped, and `Content-Type` / `Content-Length` are
left to the response.

## `retry`

```python
@retry(attempts=3, on=Exception, backoff=0.2, multiplier=2.0, max_backoff=10.0,
       jitter=True, retry_if=None, on_retry=None)
```

- `attempts` counts the first call: `attempts=3` is the first call plus up to two retries. The last
  error is raised when they run out.
- The wait before retry `n` is `backoff * multiplier ** (n - 1)` seconds, capped at `max_backoff`.
  `jitter` picks a random point in the upper half of that wait, so many callers don't all retry at
  once. Async functions wait with `asyncio.sleep`, plain ones with `time.sleep`.
- Only errors matching `on` are retried, and only when `retry_if(exc)` (if given) returns true:
  `retry(on=HTTPError, retry_if=lambda e: e.status >= 500)`.
- `CircuitOpenError` and `BulkheadFullError` are not retried unless you name them in `on`, since
  trying again straight away can't help.
- `on_retry(attempt, exc, delay)` runs before each wait (sync or async). Each retry also writes a
  `retry.attempt` event on the `cheema.events` logger at WARNING.
- `@retry` with no arguments uses the defaults.

## `timeout`

```python
@timeout(2.0)
async def fetch(): ...

async with timeout(0.5, name="cache lookup"):
    await cache.get(key)
```

When the time runs out the call is cancelled and `TimeLimitError` is raised. A `TimeoutError` the
call raises itself passes through unchanged. Plain functions can't be stopped safely from outside,
so `timeout()` on one raises `TypeError`; give the blocking call its own timeout (most clients
have one) or run it with `asyncio.to_thread` inside an async function.

The app's own `request_timeout` still bounds the whole request; `timeout()` bounds one call within
it.

## `CircuitBreaker`

```python
CircuitBreaker(name=None, *, failure_threshold=5, reset_timeout=30.0, half_open_calls=1,
               on=Exception, exclude=(), on_state_change=None)
```

| State | Calls | Moves to |
| --- | --- | --- |
| `closed` | go through; failures in a row are counted, a success resets the count | `open` after `failure_threshold` failures in a row |
| `open` | rejected with `CircuitOpenError` | `half_open` once `reset_timeout` seconds have passed |
| `half_open` | up to `half_open_calls` trial calls go through, the rest are rejected | `closed` when all trials succeed, `open` when one fails |

- Only errors matching `on` count as failures. Errors in `exclude` (a `404` you raise on purpose, a
  validation error) and errors outside `on` count as neither success nor failure.
- Use it as a decorator (`@payments`), with `with payments:` / `async with payments:`, or through
  `payments.call(fn, *args)` (await it for an async `fn`).
- `state`, `retry_after()`, `reset()` and `info()` (state, failures in a row, counts of successful,
  failed, rejected and ignored calls, the last error's type, and seconds until a trial).
- State changes write `circuit.open` (WARNING), `circuit.half_open` and `circuit.closed` events, and
  call `on_state_change(name, old, new)` if you pass one.
- One breaker is shared by every caller in the process, across threads and event loops. Each
  worker process has its own; they don't share state.
- A breaker with no `name` takes the name of the first function it decorates.

## `Bulkhead` and `bulkhead()`

```python
@bulkhead(10, max_wait=0.0, name=None)
```

At most `max_concurrent` calls run at once. A call that finds no free slot waits up to `max_wait`
seconds for one, then fails with `BulkheadFullError`. The default of 0 fails straight away, which
keeps one slow dependency from tying up every worker. `Bulkhead(...)` also works with `with` /
`async with`, `acquire()` / `acquire_async()` and `release()`, and has `active` and `info()`
(running, peak, accepted and rejected counts). It is per process, like the breaker.

`Cheema(max_concurrency=...)` limits requests to the whole app; a bulkhead limits one call or route.

## Watching them

Named breakers and bulkheads are listed by `circuit_breakers()` and `bulkheads()`, and show up in
the [actuator](actuator.md) without any setup:

- `GET /actuator/circuitbreakers` (add `"circuitbreakers"` to `include`) returns
  `{"circuitBreakers": {...}, "bulkheads": {...}}` with each one's `info()`.
- `/actuator/metrics` and the status route include them.
- `/actuator/prometheus` adds `cheema_circuit_breaker_state{name,state}`,
  `cheema_circuit_breaker_calls_total{name,outcome}`, `cheema_bulkhead_active{name}`,
  `cheema_bulkhead_max_concurrent{name}` and `cheema_bulkhead_rejected_total{name}`.
- The admin dashboard has a Breakers tab.

## Compared with Resilience4j

| Resilience4j / Spring | py-cheema-api |
| --- | --- |
| `@Retry`, `RetryConfig.maxAttempts`, `waitDuration`, exponential backoff | `@retry(attempts=..., backoff=..., multiplier=...)` |
| `retryExceptions`, `ignoreExceptions`, `retryOnException` | `on=`, `retry_if=` |
| `@TimeLimiter` | `@timeout(seconds)` |
| `@CircuitBreaker`, `failureRateThreshold`, `waitDurationInOpenState`, `permittedNumberOfCallsInHalfOpenState` | `CircuitBreaker(failure_threshold=..., reset_timeout=..., half_open_calls=...)`; counts failures in a row, not a rate over a window |
| `ignoreExceptions`, `recordExceptions` | `exclude=`, `on=` |
| `@Bulkhead` (semaphore), `maxConcurrentCalls`, `maxWaitDuration` | `@bulkhead(max_concurrent, max_wait=...)` |
| `/actuator/circuitbreakers` | `include=[..., "circuitbreakers"]` |
| Fallback methods | `try` / `except CircuitOpenError:` around the call |
