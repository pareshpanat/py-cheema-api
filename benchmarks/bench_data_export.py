"""Compare streaming row export in Cheema with pandas.

Each engine runs in its own subprocess so peak memory (RSS) is not shared.
pandas is optional: without it, only Cheema is measured.

    python benchmarks/bench_data_export.py --rows 1000000 --repeat 3

Cheema is timed from a row generator to the last body chunk, written to a null
sink. pandas is timed as build-a-DataFrame-from-the-same-generator plus
serialise, which is the realistic path when rows arrive as dicts.
"""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time

CHILD = r"""
import asyncio, json, resource, sys, time
engine, n = sys.argv[1], int(sys.argv[2])

def rows():
    for i in range(n):
        yield {"id": i, "name": f"user{i}", "score": i * 0.5, "active": i % 2 == 0}

out = {"engine": engine, "rows": n}
if engine == "cheema":
    from cheema.data import CSVResponse, NDJSONResponse

    async def run(cls, **kw):
        resp, size = cls(rows(), **kw), 0
        async def send(m):
            nonlocal size
            if m["type"] == "http.response.body":
                size += len(m.get("body", b""))
        t = time.perf_counter()
        await resp.send(send)
        return time.perf_counter() - t, size

    out["csv_s"], out["csv_bytes"] = asyncio.run(run(CSVResponse, columns=["id", "name", "score", "active"]))
    out["ndjson_s"], out["ndjson_bytes"] = asyncio.run(run(NDJSONResponse))
else:
    import pandas as pd
    t = time.perf_counter(); df = pd.DataFrame(rows()); out["build_s"] = time.perf_counter() - t
    t = time.perf_counter(); s = df.to_csv(index=False); out["csv_write_s"] = time.perf_counter() - t
    out["csv_bytes"] = len(s)
    t = time.perf_counter(); s = df.to_json(orient="records", lines=True); out["ndjson_write_s"] = time.perf_counter() - t
    out["ndjson_bytes"] = len(s)
out["max_rss_mb"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
print(json.dumps(out))
"""


def run_child(engine: str, rows: int) -> dict:
    proc = subprocess.run([sys.executable, "-c", CHILD, engine, str(rows)], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else "child failed")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def median(samples: list[dict], key: str) -> float:
    return statistics.median(s[key] for s in samples)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", type=int, default=1_000_000)
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--json", action="store_true", help="print raw results as JSON")
    args = ap.parse_args()

    cheema = [run_child("cheema", args.rows) for _ in range(args.repeat)]
    try:
        pandas = [run_child("pandas", args.rows) for _ in range(args.repeat)]
    except RuntimeError as exc:
        pandas = []
        print(f"pandas not measured: {exc}", file=sys.stderr)

    result = {
        "rows": args.rows,
        "python": sys.version.split()[0],
        "cheema": {k: median(cheema, k) for k in ("csv_s", "ndjson_s", "max_rss_mb")},
    }
    if pandas:
        result["pandas"] = {k: median(pandas, k) for k in ("build_s", "csv_write_s", "ndjson_write_s", "max_rss_mb")}
        p = result["pandas"]
        p["csv_total_s"] = p["build_s"] + p["csv_write_s"]
        p["ndjson_total_s"] = p["build_s"] + p["ndjson_write_s"]

    if args.json:
        print(json.dumps(result, indent=2))
        return
    c = result["cheema"]
    print(f"rows={args.rows:,}  python={result['python']}  median of {args.repeat}")
    print(f"cheema  csv {c['csv_s']:.2f}s  ndjson {c['ndjson_s']:.2f}s  peak RSS {c['max_rss_mb']:.0f} MB")
    if pandas:
        p = result["pandas"]
        print(f"pandas  csv {p['csv_total_s']:.2f}s  ndjson {p['ndjson_total_s']:.2f}s  peak RSS {p['max_rss_mb']:.0f} MB")


if __name__ == "__main__":
    main()
