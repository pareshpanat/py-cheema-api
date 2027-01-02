# Scheduled jobs

Run a function every few seconds, minutes or hours, or on a cron line. Workers that share a lock run each run once, so `cheema run --workers 4` doesn't run
your nightly report four times. Standard library only; `RedisLock` uses the `[redis]` extra.

```python
from cheema import Cheema

app = Cheema()

@app.every(minutes=5)
async def refresh_rates():
    ...

@app.cron("0 2 * * *", timezone="America/Phoenix", name="nightly")
def nightly_report():          # plain functions run in a thread
    ...
```

`app.every()` and `app.cron()` add jobs to the app's scheduler, which starts once the app has
started and stops before shutdown. Jobs take no arguments; reach shared things through a module,
`app.state` or a closure.

## Once across workers

Every run has a slot: the moment it was due. Interval slots line up on multiples of the interval
since the Unix epoch, and cron slots are the times the line names, so every worker computes the
same slots. Before running a slot a worker takes that slot's lock, and only the worker that gets it
runs the job. The lock decides how far "once" reaches:

| Lock | Reaches | Use it for |
| --- | --- | --- |
| `MemoryLock()` (the default) | one process | development, or a single process |
| `SQLiteLock("scheduler.db")` | every process on one machine | `cheema run --workers 4` on one server |
| `RedisLock("redis://...")` | every machine | several servers or containers |

```python
from cheema import Cheema, Scheduler, SQLiteLock, RedisLock

app = Cheema()
app.add_scheduler(Scheduler(lock=SQLiteLock("scheduler.db")))   # add it before using app.every()

@app.every(hours=1)
async def prune_sessions(): ...
```

`RedisLock` takes a `url`, a redis-py asyncio `client`, or a connected `RedisDatabase`
(`RedisLock(database=redis_db)`, added with `app.add_database()` first). Keep a `SQLiteLock` file on
a local disk, not a network drive.

Several schedulers on one lock need different names (`Scheduler(name="mail")`), and several apps on
one Redis different prefixes (`RedisLock(url, prefix="shop:scheduler")`). Otherwise jobs with equal
names share their runs.

Your own lock works too: anything with these two methods, such as a lock table in your database.

```python
class MyLock:
    async def acquire(self, key: str, owner: str, ttl: float) -> bool: ...   # True: you hold key for ttl seconds
    async def release(self, key: str, owner: str) -> None: ...
    # optional: async connect() and close(), called at startup and shutdown
```

## Running jobs in their own process

To keep scheduled work off the API processes, register the scheduler with `run=False` there and run
it with `cheema worker`:

```python
app.add_scheduler(Scheduler(lock=RedisLock("redis://cache:6379")), run=False)
```

```bash
cheema run main:app --workers 4     # serves requests, runs no scheduled jobs
cheema worker main:app              # runs job queues, broker consumers and scheduled jobs
cheema worker main:app --scheduler scheduler   # only this scheduler
```

With a shared lock you can run more than one `cheema worker` for safety; each run still happens once.

## Intervals

```python
@app.every(30)                          # seconds
@app.every(minutes=5)
@app.every(hours=24, offset=2 * 3600)   # every day at 02:00 UTC
@app.every(minutes=10, jitter=20)       # up to 20 s of random delay, to spread load
@app.every(hours=1, run_on_start=True)  # also once as the app starts
```

`offset` shifts the slots: with `hours=24, offset=7200` they fall at 02:00 UTC. `run_on_start` runs
the job as the scheduler starts, once across the workers that share the lock and start within a
minute of each other.

## Cron lines

Five fields: minute, hour, day of month, month, day of week.

| Field | Values | Examples |
| --- | --- | --- |
| minute | 0-59 | `0`, `*/15`, `0,30` |
| hour | 0-23 | `9`, `8-18`, `8-18/2` |
| day of month | 1-31 | `1`, `1,15`, `*` |
| month | 1-12 or `jan`-`dec` | `jan,jul`, `*/3` |
| day of week | 0-6 from Sunday (7 is Sunday too) or `sun`-`sat` | `mon-fri`, `sat,sun` |

`@hourly`, `@daily` (`@midnight`), `@weekly`, `@monthly` and `@yearly` (`@annually`) work too. As in
classic cron, when both day fields are set a day matches either: `0 12 13 * fri` runs on the 13th
and on every Friday. `*` and `*/1` don't count as set; `*/2` does, unlike in some crons.

Times are wall-clock times in `timezone`, UTC by default. Pass an IANA name such as
`"America/Phoenix"`, `"local"` for the server's zone, or a `tzinfo`. On the day clocks go forward, a
time that doesn't exist (02:30 in New York in March) doesn't run; on the day they go back, a time that
happens twice runs once.

## Overlap, timeouts and late runs

- **Overlap.** A job doesn't overlap itself by default: if its last run is still going on any worker
  that shares the lock, the next slot is skipped and counted. Pass `overlap=True` to allow it. A
  worker that is killed during a run blocks the job for at most a minute. The lock is renewed on the
  event loop, so an `async def` job must not block the loop for over a minute; use `def` for such
  work.
- **Timeouts.** `timeout=30` stops waiting after 30 seconds and records `timed_out`. An async job is
  cancelled; a plain function keeps running in its thread, because Python can't stop a thread.
- **Late runs.** Runs that were due while the app was down aren't caught up. A run that starts more
  than `misfire_grace` seconds late (60 by default, `Scheduler(misfire_grace=...)`) is skipped and
  logged as `scheduler.missed`.
- **Shutdown.** `stop()` starts no new runs and waits `shutdown_timeout` seconds (30 by default) for
  running ones, then cancels them.
- **Failures.** An exception is caught, counted and logged as `scheduler.failed`; the job keeps its
  schedule. For retries with backoff, catch and retry inside the job.

## Managing jobs

```python
scheduler = app.schedulers["scheduler"]
scheduler.pause("nightly")         # skip runs until resumed
scheduler.resume("nightly")
await scheduler.run_now("nightly")  # run here, now; returns "succeeded", "failed", "timed_out" or "skipped"
scheduler.remove("nightly")
scheduler.info()                    # every job, its trigger, next and last run, counts and last error
```

A job's name is its module and function name unless you pass `name=`. Each job records `runs`,
`failures`, `skipped`, `last_run`, `last_status`, `last_duration_seconds`, `last_error` and `next_run`
for the process it runs in.

## Seeing jobs in the actuator

With the actuator on, `GET /actuator/scheduledtasks` lists every scheduler and its jobs (gated by
`auth=`, like the other endpoints), `/actuator/metrics` includes them, and `/actuator/prometheus` adds
`cheema_scheduled_runs_total`, `cheema_scheduled_failures_total` and `cheema_scheduled_skipped_total`
for each job, counted in the process that serves the request.

```python
app.add_actuator(include=["health", "scheduledtasks", "prometheus"], auth=check_token)
```

## Log events

| Event | When |
| --- | --- |
| `scheduler.started`, `scheduler.stopped` | the scheduler starts or stops |
| `scheduler.ran` (debug) | a run succeeded |
| `scheduler.failed` | a run raised; `error_kind` and `error_message` say what |
| `scheduler.timed_out` | a run passed its `timeout` |
| `scheduler.skipped` | the last run was still going |
| `scheduler.missed` | a run started more than `misfire_grace` seconds late |
| `scheduler.lock_failed` | the lock raised; the run is skipped rather than risk running twice |
| `scheduler.cancelled` | runs were cancelled at shutdown |
