# Benchmark Methodology

py-cheema-api's positioning is **lightweight, stdlib-only, zero build step**. These
benchmarks are designed to prove that claim honestly, not to chase raw
throughput numbers against compiled-extension frameworks. Every category below
answers a real deployment question, not just "requests per second."

## Why these categories

Most framework benchmarks only measure throughput under load. That is one
axis. For a stdlib-only framework, the more interesting axes are **startup
cost**, **memory footprint**, and **dependency surface** — because those are
where "lightweight" actually pays off in production (cold starts, container
density, security surface).

| Category | What it measures | Why it matters for py-cheema-api |
|---|---|---|
| Cold start time | Time from `python app.py` to first successful response | Serverless/Lambda-style deploys, CI test suites, dev reload loops |
| Memory footprint (RSS) | Resident memory at idle and under load | Container density — how many instances per host/node |
| Install footprint | `pip install` size, transitive dependency count | Attack surface, Docker layer size, `pip install` time |
| HTTP throughput (uncached) | req/s on GET/POST routes, no response caching | Apples-to-apples with FastAPI+uvicorn and turboapi's own uncached tables |
| p50/p99 latency | Tail latency under concurrent load | User-facing responsiveness, not just aggregate throughput |
| Dependency-free validation | Overhead of `Model`+`field()` vs Pydantic v2 | Cost of the "no required dependencies" path specifically |

## Comparison targets

- **FastAPI + uvicorn** (industry baseline, same ergonomics class)
- **turboapi** (Zig-core competitor, same "Turbo" naming space, opposite
  tradeoff — compiled speed vs. zero-dependency portability)
- **py-cheema-api** with Pydantic extra installed, and without (to isolate the
  stdlib-only path)

## Test conditions (must be disclosed per run)

- Python version and whether free-threaded (`3.14t`) or standard build
- OS / kernel, CPU model, whether run in Docker or bare metal
- Number of workers/threads for each framework (match worker count, don't let
  one framework use more parallelism than another)
- Whether response caching / DB caching is enabled or disabled (disable for
  fairness, note explicitly if left on)
- Load generator (e.g. `wrk`, `hey`, `oha`) with exact command line
  reproduced in the report
- 3 clean runs minimum, report median with min/max range — a single run is
  not a benchmark

## Routes to test (mirror common real-world shapes)

1. `GET /health` — zero-arg handler, no params
2. `GET /items/{id}` — path param with type coercion
3. `GET /items?limit=&offset=` — query params
4. `POST /items` — JSON body with model validation
5. `GET /items/{id}` with a dependency (`Depends()`) — exercises DI overhead,
   not just the fast path

Testing only the zero-arg route (as some frameworks headline) overstates real
throughput, since most production routes have params, validation, or DI.

## Startup time test

```bash
# cold start, average of 20 runs
for i in $(seq 1 20); do
  START=$(date +%s.%N)
  python app.py &
  PID=$!
  until curl -s http://127.0.0.1:8000/health > /dev/null 2>&1; do sleep 0.01; done
  END=$(date +%s.%N)
  echo "$END - $START" | bc
  kill $PID
done
```

## Memory footprint test

```bash
# idle RSS, then RSS after sustained load
python -c "import psutil, subprocess, time; ..."  # measure at t=0 and t=60s under load
```

Report both **idle RSS** (import + framework init only) and **loaded RSS**
(after 60s of sustained traffic) — idle RSS shows the "stdlib-only" cost
directly; loaded RSS shows whether that gap holds up under GC pressure.

## Install footprint test

```bash
pip install --no-cache-dir py-cheema-api
pip install --no-cache-dir fastapi uvicorn
pip install --no-cache-dir turboapi
du -sh $(python -c "import site; print(site.getsitepackages()[0])")
pip list | wc -l   # transitive dependency count
```

## What "winning" looks like

py-cheema-api is not trying to top the throughput table. A credible result
set looks like:

- Uncached HTTP throughput within a reasonable band of turboapi's Python
  fallback path (not its native FFI path) and clearly ahead of FastAPI+uvicorn
  on routes with validation, since stdlib validation avoids Pydantic overhead
- Meaningfully lower cold-start time and idle RSS than both competitors
- Meaningfully smaller install footprint (no Zig toolchain, no free-threaded
  Python requirement, no Pydantic-by-default)

Publish the raw numbers, the losses included. A benchmark page that only
shows wins reads as marketing, not evidence — and undermines the credibility
you're trying to build against a competitor whose own README already invites
scrutiny of its numbers.

## Published results: py-cheema-api vs FastAPI

Measured 2026-12-28: py-cheema-api 1.2.2 plus the route fallback fix, and
FastAPI 0.169.1 with pydantic 2.14, both served by uvicorn 0.55.0 (one worker,
access log off, no uvloop or httptools), sync handlers, Python 3.13 on a shared
4-core cloud VM (Xeon, 2.1 GHz). Each server was pinned to one core and the load
generator (64 keep-alive connections) to the other three. The two frameworks
took turns, scenario by scenario, for 15 rounds. Higher req/s is better; lower
p99 is better.

| Scenario | Cheema req/s | FastAPI req/s | Ratio | p99 ms (Cheema / FastAPI) |
|---|---:|---:|---:|---:|
| `GET /hello` | 3,093 | 2,770 | 1.15x | 40 / 41 |
| Path-param GET | 3,326 | 2,626 | 1.23x | 40 / 44 |
| Query-param GET | 2,995 | 2,363 | 1.26x | 33 / 49 |
| Small POST (2 fields) | 2,730 | 2,291 | 1.15x | 48 / 50 |
| Large POST (about 2 KB, nested) | 2,048 | 1,877 | 1.13x | 57 / 68 |
| 100-row JSON list | 1,461 | 683 | 1.86x | 75 / 135 |

Reading the table:

- Cheema was about 1.1x to 1.3x faster than FastAPI on the small requests and
  about 1.9x faster on the 100-row list, with equal or lower p99 latency.
- Ratio is the median of the round-by-round ratios, so it can differ slightly
  from dividing the two req/s columns.
- The machine is shared and noisy. In the middle half of rounds the small
  request ratios ranged from 1.0x to 1.4x, and the list from 1.8x to 2.2x.
- **Only the ratios are meaningful.** Absolute req/s depends on the machine.
- The load generator is not part of this repository.
- Not measured: real endpoints, database latency, multiple workers, HTTP/2 or
  TLS, long soak runs, install footprint.

### Large request bodies: a regression that was found and fixed

An earlier run of the same harness showed Cheema at **0.56x** of FastAPI on the
2 KB POST (about 1,485 vs 2,644 req/s). Cause: the stdlib `Model` validator
re-inspected the type of every value (about 190 values in that body), costing
about 746 µs per request against about 17 µs for pydantic's compiled core.

The validator now compiles each `Model`'s field types once into specialised
closures and falls back to the original path to build error details, so error
messages and `loc` values are unchanged. Validation of the same body measured
about 33 µs in a micro-benchmark (down from about 600 µs), which is what moved
the large-POST result from 0.56x to 1.57x in that harness.

Models that use `field_validator` / `model_validator` hooks, unions, `Decimal`,
dataclasses, TypedDicts or pydantic fields still use the general path and do
not get this speedup. Declaring a very large body as a pydantic `BaseModel` is
still an option, and cheema accepts it.

## Published results: streaming export vs pandas

`benchmarks/bench_data_export.py` exports rows from a generator through
`CSVResponse` and `NDJSONResponse`, and through pandas (`DataFrame(rows)` then
`to_csv` / `to_json(orient="records", lines=True)`). Each engine runs in its own
subprocess so peak RSS is not shared. 1,000,000 rows of 4 columns (int, string,
float, bool), Python 3.13.18 in a fresh virtual environment, pinned to one core,
null sink, the same VM as above on 2026-12-28. Times are the middle of five sets
of runs.

| Metric | Cheema | pandas 3.1 |
|---|---:|---:|
| CSV, 1M rows | 4.4 s | 3.4 s |
| NDJSON, 1M rows | 9.2 s | 2.7 s |
| Peak RSS | 34 MB | 810 MB |
| Installed size, without bytecode | about 1.2 MB, no dependencies | about 96 MB (pandas and numpy only) |
| Cold import | about 0.19 s | about 0.34 s |

Reading the table:

- The win is memory. Cheema streams in batches, so peak memory did not grow
  with the row count, where pandas holds the whole table.
- **pandas is faster at CSV**, by about 1.2x to 1.5x between runs.
- **pandas is about 3.4x faster at NDJSON**, and faster whenever the data is
  already in a DataFrame. These are losses and are reported as such.
- Cheema's CSV uses `\r\n`, so its output is about 3% larger for the same rows.
- Peak RSS depends on the Python environment. With extra packages that load at
  startup it was about 48 MB.
- Not measured: network, a real ASGI server, other schemas, wide tables,
  compute (filter, group, join), or other pandas-free libraries.
- Cheema has no DataFrame or array type, so this is not a pandas or numpy
  replacement. It compares the export path only.

## Reproducibility

Ship `benchmarks/bench_runtime.py` results as JSON alongside a `baseline.json`
(you already have the CI gate for this — reuse it for the public-facing
report). Publish the exact commit hash, environment, and command line used to
produce every number in the README table. Anyone should be able to clone the
repo and reproduce your numbers within noise.
