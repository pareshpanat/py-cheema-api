"""Everything that has to work before a release, in one command.

Run it from the repository, without installing anything:

    python -m tools.release_check                     # the test suite, then every check
    python -m tools.release_check --only mcp          # one module, or one check: --only mcp.check_stdio
    python -m tools.release_check --only tests        # the test suite alone
    python -m tools.release_check --require-all       # a check that can't run here is a failure

The tests look at the framework from inside. The checks use it from outside: real servers and workers
in processes of their own, killed, restarted and put under load, with clients that leave, and with the
real databases and brokers. Before a release, run it on a machine that has all of them, with
``--require-all``. ``CHEEMA_TEST_POSTGRES``, ``CHEEMA_TEST_MYSQL``, ``CHEEMA_TEST_REDIS``,
``CHEEMA_TEST_RABBITMQ`` and ``CHEEMA_TEST_MONGODB`` say where the servers are. They have to be test
servers: the checks make and remove tables, keys and queues whose names begin with ``cheema_check``.

A check is a function in a module of this folder whose name starts with ``check_``, plain or async.
Its docstring is one line, the title. It fails by raising, and raises ``Skip`` when something it needs
isn't here. Each one runs in a process of its own and has a minute. Needs Linux or macOS.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib
import inspect
import json
import os
import pkgutil
import re
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Optional

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
# Started as "python tools/release_check", this folder comes first, and its mcp.py would hide the package of that name.
sys.path[:] = [str(ROOT), *(p for p in sys.path if Path(p or ".").resolve() not in (HERE, ROOT))]

AT_ONCE = 3
CHECK_SECONDS = 60
SUITE_PARTS = 4
SUITE_SECONDS = 900


def module_names() -> list[str]:
    return [m.name for m in pkgutil.iter_modules([str(HERE)]) if m.name not in ("common", "__main__")]


def checks_in(module: str) -> dict[str, str]:
    """The names of a module's checks with their titles, in the order they are written."""
    found = importlib.import_module(f"tools.release_check.{module}")
    checks = [f for n, f in vars(found).items() if n.startswith("check_") and inspect.isfunction(f) and f.__module__ == found.__name__]
    return {f"{module}.{f.__name__}": (inspect.getdoc(f) or f.__name__).splitlines()[0] for f in checks}


def run_one(name: str) -> int:
    """In the check's own process: run it and print how it went as the last line."""
    from tools.release_check.common import Skip

    module, _, function = name.partition(".")
    try:
        result = getattr(importlib.import_module(f"tools.release_check.{module}"), function)()
        if inspect.isawaitable(result):
            async def wait() -> None:
                await result

            asyncio.run(wait())
        outcome, why = "pass", ""
    except Skip as exc:
        outcome, why = "skipped", str(exc)
    except BaseException as exc:  # a check that exits has failed too
        outcome, why = "FAIL", "".join(traceback.format_exception(exc))
    sys.stdout.flush()
    print("\n" + json.dumps([outcome, why]), flush=True)
    return 0


def run_group(command: list[str], seconds: float) -> tuple[Optional[int], str]:
    """Run a command with everything it starts, and leave none of that behind. The exit code is None when time ran out."""
    with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as output:
        process = subprocess.Popen(command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, start_new_session=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        try:
            code: Optional[int] = process.wait(seconds)
        except subprocess.TimeoutExpired:
            code = None
        finally:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        output.seek(0)
        return code, output.read()


def check(name: str) -> tuple[str, str, float]:
    started = time.monotonic()
    code, output = run_group([sys.executable, str(HERE), "--run", name], CHECK_SECONDS)
    took = time.monotonic() - started
    if code is None:
        return "FAIL", f"{output[-3000:]}\nnot done after {CHECK_SECONDS} seconds", took
    printed, _, last = output.rstrip().rpartition("\n")
    try:
        outcome, why = json.loads(last)
    except ValueError:
        return "FAIL", f"{output[-3000:]}\nits process ended with exit code {code}", took
    return outcome, f"{why}\n{printed.strip()[-3000:]}".strip() if outcome == "FAIL" else why, took


def test_suite() -> tuple[str, str, float]:
    """Run tests/ in a few processes at once."""
    files = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "tests").glob("test_*.py"))
    started = time.monotonic()

    def part(number: int) -> tuple[Optional[int], str]:
        command = [sys.executable, "-m", "pytest", "-q", "-rs", "--tb=short", "-p", "no:cacheprovider", *files[number::SUITE_PARTS]]
        return run_group(command, SUITE_SECONDS)

    with ThreadPoolExecutor(SUITE_PARTS) as pool:
        parts = list(pool.map(part, range(SUITE_PARTS)))
    took = time.monotonic() - started
    counts = {word: sum(int(n) for _, text in parts for n in re.findall(rf"(\d+) {word}", text.rstrip().rpartition("\n")[2])) for word in ("passed", "failed", "error", "skipped")}
    summary = ", ".join(f"{n} {word}" for word, n in counts.items() if n)
    bad = [text[-6000:] for code, text in parts if code != 0]
    if bad or not counts["passed"]:
        return "FAIL", summary + "\n" + "\n".join(bad), took
    skipped = sorted({line for _, text in parts for line in text.splitlines() if line.startswith("SKIPPED")})
    return "pass", "\n".join([summary, *skipped]), took


def report(outcome: str, title: str, why: str, took: float) -> None:
    print(f"{outcome:8}{title}  ({took:.1f} s)" + (f": {why}" if outcome == "skipped" else ""))
    if outcome == "FAIL":
        print("\n".join("        " + line for line in why.splitlines()))
    sys.stdout.flush()


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.release_check", description="The test suite and every check that has to pass before a release.")
    parser.add_argument("--only", action="append", metavar="NAME", help="a module, a check such as jobs.check_x, or 'tests' (repeatable)")
    parser.add_argument("--require-all", action="store_true", help="count a check that can't run here as a failure")
    parser.add_argument("--list", action="store_true", help="print the names and titles of the checks, and run nothing")
    parser.add_argument("--run", metavar="NAME", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.run:
        return run_one(args.run)

    titles: dict[str, str] = {}
    results: list[str] = []
    for module in module_names():
        try:
            titles.update(checks_in(module))
        except Exception as exc:  # noqa: BLE001
            results.append("FAIL")
            report("FAIL", f"{module}: can't be imported", "".join(traceback.format_exception(exc)), 0.0)
    if args.only:
        known = {"tests", *titles, *(name.partition(".")[0] for name in titles)}
        unknown = [name for name in args.only if name not in known]
        if unknown:
            parser.error(f"no such check or module: {', '.join(unknown)}")
        titles = {name: title for name, title in titles.items() if name in args.only or name.partition(".")[0] in args.only}
    if args.list:
        print("\n".join(f"{name}: {title}" for name, title in titles.items()))
        return 0

    def count(outcome: str) -> None:
        results.append("FAIL" if outcome == "skipped" and args.require_all else outcome)

    if not args.only or "tests" in args.only:
        outcome, why, took = test_suite()
        report(outcome, f"tests: {why.partition(chr(10))[0]}", why, took)
        if outcome == "pass":
            print("\n".join("        " + line for line in why.splitlines()[1:]))
        count(outcome)
    with ThreadPoolExecutor(AT_ONCE) as pool:
        running: dict[Any, str] = {pool.submit(check, name): name for name in titles}
        for done in as_completed(running):
            name = running[done]
            outcome, why, took = done.result()
            report(outcome, f"{name}: {titles[name]}", why, took)
            count(outcome)
    words = {"pass": "passed", "FAIL": "failed", "skipped": "skipped"}
    print("\n" + ", ".join(f"{results.count(outcome)} {word}" for outcome, word in words.items() if results.count(outcome)) if results else "nothing ran")
    return 1 if "FAIL" in results or not results else 0


if __name__ == "__main__":
    sys.exit(main())
