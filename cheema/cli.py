"""``cheema`` command line: run an app with an ASGI server, optionally reloading on change.

    cheema dev main:app            # 127.0.0.1:8000, reload on
    cheema run main:app --workers 4
    cheema openapi main:app > openapi.json
    cheema worker main:app         # run the app's job queues apart from the API
    cheema security main:app       # what production mode would refuse, before you deploy
    cheema --version

Reload is stdlib-only: a supervisor process polls file modification times and restarts
the server process when a watched file changes. Serving needs uvicorn
(``pip install "py-cheema-api[server]"``).
"""
from __future__ import annotations

import argparse
import asyncio
import fnmatch
import importlib
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import nullcontext
from typing import Callable, Iterable, Optional, Sequence

DEFAULT_RELOAD_INCLUDES = ("*.py",)
DEFAULT_RELOAD_EXCLUDES = (
    ".*",
    "__pycache__",
    "*.pyc",
    "*.pyo",
    "*~",
    "venv",
    "env",
    "node_modules",
    "build",
    "dist",
    "*.egg-info",
)
_AUTO_DETECT = ("main", "app", "api")


class FileWatcher:
    """Poll a set of directories for created, modified and deleted files."""

    def __init__(self, directories: Iterable[str], *, includes: Sequence[str] = DEFAULT_RELOAD_INCLUDES, excludes: Sequence[str] = DEFAULT_RELOAD_EXCLUDES):
        self.directories = [os.path.abspath(d) for d in directories] or [os.getcwd()]
        self.includes = tuple(includes) or DEFAULT_RELOAD_INCLUDES
        self.excludes = tuple(excludes)
        self._mtimes = self.snapshot()

    def _excluded(self, name: str) -> bool:
        return any(fnmatch.fnmatch(name, pattern) for pattern in self.excludes)

    def _included(self, name: str) -> bool:
        return any(fnmatch.fnmatch(name, pattern) for pattern in self.includes) and not self._excluded(name)

    def snapshot(self) -> dict[str, tuple[int, int]]:
        out: dict[str, tuple[int, int]] = {}
        for root_dir in self.directories:
            for dirpath, dirnames, filenames in os.walk(root_dir):
                dirnames[:] = [d for d in dirnames if not self._excluded(d)]
                for filename in filenames:
                    if not self._included(filename):
                        continue
                    path = os.path.join(dirpath, filename)
                    try:
                        st = os.stat(path)
                    except OSError:
                        continue
                    out[path] = (st.st_mtime_ns, st.st_size)
        return out

    def changes(self) -> list[str]:
        """Files changed since the last call (or since the watcher was created)."""
        current = self.snapshot()
        previous = self._mtimes
        changed = [p for p, sig in current.items() if previous.get(p) != sig]
        changed.extend(p for p in previous if p not in current)
        self._mtimes = current
        return sorted(changed)


def _stop_process(proc: subprocess.Popen, timeout: float = 5.0):
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def run_with_reload(
    command: Sequence[str],
    watcher: FileWatcher,
    *,
    interval: float = 0.5,
    popen: Callable[..., subprocess.Popen] = subprocess.Popen,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = lambda msg: print(msg, file=sys.stderr, flush=True),
) -> int:
    """Run ``command`` and restart it whenever ``watcher`` reports changes. Ctrl+C stops it."""
    proc = popen(list(command))
    exited_reported = False
    try:
        while True:
            sleep(interval)
            changed = watcher.changes()
            if changed:
                shown = ", ".join(os.path.relpath(p) for p in changed[:3])
                more = f" and {len(changed) - 3} more" if len(changed) > 3 else ""
                log(f"cheema: {shown}{more} changed, reloading")
                _stop_process(proc)
                proc = popen(list(command))
                exited_reported = False
                continue
            code = proc.poll()
            if code is not None and not exited_reported:
                log(f"cheema: server exited with code {code}; waiting for file changes to restart")
                exited_reported = True
    except KeyboardInterrupt:
        return 0
    finally:
        _stop_process(proc)  # also after an error: a server left behind keeps the port


def _stop_on_signals():
    """Make SIGTERM (and SIGINT, even in a background job) stop the reload supervisor cleanly."""
    def _raise(signum, frame):
        raise KeyboardInterrupt

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _raise)
        except (ValueError, OSError):  # pragma: no cover - not the main thread
            pass


def _detect_app(app_dir: str) -> Optional[str]:
    for module in _AUTO_DETECT:
        if os.path.isfile(os.path.join(app_dir, f"{module}.py")):
            return f"{module}:app"
    return None


def _normalize_app_ref(ref: str) -> str:
    ref = ref.strip()
    module, _, attr = ref.partition(":")
    if module.endswith(".py"):
        module = module[:-3]
    module = module.replace("\\", ".").replace("/", ".").strip(".")
    return f"{module}:{attr or 'app'}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cheema", description="Run py-cheema-api apps.")
    parser.add_argument("--version", action="version", version=f"py-cheema-api {_package_version()}")
    sub = parser.add_subparsers(dest="command", required=True)
    o = sub.add_parser("openapi", help="print the app's OpenAPI document as JSON", description="print the app's OpenAPI document as JSON")
    o.add_argument("app", nargs="?", help="app import string, e.g. main:app (default: main:app, app:app or api:app if the file exists)")
    o.add_argument("--app-dir", default=".", help="directory to import the app from (default: current directory)")
    o.add_argument("--factory", action="store_true", help="treat the import string as a factory that returns the app")
    o.add_argument("--profile", default=None, metavar="NAMES", help="active config profiles, comma-separated (sets CHEEMA_PROFILE)")
    o.add_argument("--output", "-o", default=None, metavar="FILE", help="write to FILE instead of standard output")
    o.add_argument("--indent", type=int, default=2, help="JSON indent (default: 2; 0 for compact)")
    w = sub.add_parser("worker", help="run the app's job queues, broker consumers and scheduled jobs (no HTTP server)", description="run the app's job queues, broker consumers and scheduled jobs (no HTTP server): starts the app, runs the workers of every queue added with app.add_job_queue(), the subscribers of every broker added with app.add_broker() and the jobs of every scheduler added with app.add_scheduler(), and stops cleanly on Ctrl+C or SIGTERM")
    w.add_argument("app", nargs="?", help="app import string, e.g. main:app (default: main:app, app:app or api:app if the file exists)")
    w.add_argument("--app-dir", default=".", help="directory to import the app from (default: current directory)")
    w.add_argument("--factory", action="store_true", help="treat the import string as a factory that returns the app")
    w.add_argument("--profile", default=None, metavar="NAMES", help="active config profiles, comma-separated (sets CHEEMA_PROFILE)")
    w.add_argument("--queue", action="append", default=None, metavar="NAME", help="only run this queue (repeatable; default: every queue)")
    w.add_argument("--concurrency", type=int, default=None, metavar="N", help="workers per queue (default: the queue's own workers setting)")
    w.add_argument("--broker", action="append", default=None, metavar="NAME", help="only consume this broker (repeatable; default: every broker added with app.add_broker())")
    w.add_argument("--scheduler", action="append", default=None, metavar="NAME", help="only run this scheduler (repeatable; default: every scheduler added with app.add_scheduler())")
    w.add_argument("--burst", action="store_true", help="run the jobs that are due now, then exit (brokers aren't consumed and schedulers don't run)")
    c = sub.add_parser("cmd", help="run a command added with @app.command() (no name: list them)", description="run a command added with @app.command(); with no NAME it lists the app's commands")
    c.add_argument("--app", dest="app", default=None, metavar="APP", help="app import string, e.g. main:app (default: main:app, app:app or api:app if the file exists)")
    c.add_argument("--app-dir", default=".", help="directory to import the app from (default: current directory)")
    c.add_argument("--factory", action="store_true", help="treat the import string as a factory that returns the app")
    c.add_argument("--profile", default=None, metavar="NAMES", help="active config profiles, comma-separated (sets CHEEMA_PROFILE)")
    c.add_argument("name", nargs="?", default=None, metavar="NAME", help="the command to run")
    c.add_argument("args", nargs=argparse.REMAINDER, metavar="ARGS", help="the command's own arguments and options")
    mg = sub.add_parser("migrate", help="apply, undo or check versioned SQL migrations", description="apply, undo or check versioned SQL migrations: uses app.add_migrations() when the app has it, else the --dir folder against the --database database added with app.add_database(); the app itself isn't started")
    mg.add_argument("action", nargs="?", default="up", choices=("up", "down", "status", "validate", "repair"), help="up (default): apply pending migrations; down: undo the last one (or --steps/--to); status: list them; validate: fail if applied files changed; repair: record the files as they are now")
    mg.add_argument("--app", dest="app", default=None, metavar="APP", help="app import string, e.g. main:app (default: main:app, app:app or api:app if the file exists)")
    mg.add_argument("--app-dir", default=".", help="directory to import the app from (default: current directory)")
    mg.add_argument("--factory", action="store_true", help="treat the import string as a factory that returns the app")
    mg.add_argument("--profile", default=None, metavar="NAMES", help="active config profiles, comma-separated (sets CHEEMA_PROFILE)")
    mg.add_argument("--dir", default=None, metavar="DIR", help="migrations folder when the app has no add_migrations() (default: migrations)")
    mg.add_argument("--database", default=None, metavar="NAME", help="database name when the app has no add_migrations() (default: main)")
    mg.add_argument("--to", type=int, default=None, metavar="VERSION", help="up: stop after this version; down: undo everything above it")
    mg.add_argument("--steps", type=int, default=1, metavar="N", help="down: how many to undo (default: 1)")
    mg.add_argument("--json", action="store_true", help="status: print JSON")
    mc = sub.add_parser("mcp", help="serve the app's MCP endpoint over stdio for a local agent, or check what it offers", description="serve the app's MCP endpoint (added with app.add_mcp()) over stdio, one JSON-RPC message per line, for agents that start a local command; with --check, list the tools, resources and prompts and warn about likely problems")
    mc.add_argument("app", nargs="?", help="app import string, e.g. main:app (default: main:app, app:app or api:app if the file exists)")
    mc.add_argument("--app-dir", default=".", help="directory to import the app from (default: current directory)")
    mc.add_argument("--factory", action="store_true", help="treat the import string as a factory that returns the app")
    mc.add_argument("--profile", default=None, metavar="NAMES", help="active config profiles, comma-separated (sets CHEEMA_PROFILE)")
    mc.add_argument("--path", default=None, help="the MCP endpoint's path when the app has more than one (default: its only one)")
    mc.add_argument("--check", action="store_true", help="list what the endpoint offers and warn about likely problems, then exit (exit code 1 on errors)")
    mc.add_argument("--token-env", default=None, metavar="VAR", help="environment variable holding a bearer token to send with each message, for endpoints with auth=")
    sc = sub.add_parser("security", help="check the app's settings as production mode would, then exit", description="check the app's settings as production mode would (weak secrets, open CORS, public docs, MCP without auth, and with --strict routes without auth) and print what to fix; exit code 1 when a finding is an error, which SecurityPolicy(startup_check='refuse') would refuse")
    sc.add_argument("app", nargs="?", help="app import string, e.g. main:app (default: main:app, app:app or api:app if the file exists)")
    sc.add_argument("--app-dir", default=".", help="directory to import the app from (default: current directory)")
    sc.add_argument("--factory", action="store_true", help="treat the import string as a factory that returns the app")
    sc.add_argument("--profile", default=None, metavar="NAMES", help="active config profiles, comma-separated (sets CHEEMA_PROFILE)")
    sc.add_argument("--strict", action="store_true", help="check as SecurityPolicy.strict() would: also list routes without an auth check")
    for name, help_text, host, reload_default in (
        ("run", "serve an app (production defaults: 0.0.0.0, no reload)", "0.0.0.0", False),
        ("dev", "serve an app for development (127.0.0.1, reload on)", "127.0.0.1", True),
    ):
        p = sub.add_parser(name, help=help_text, description=help_text)
        p.add_argument("app", nargs="?", help="app import string, e.g. main:app (default: main:app, app:app or api:app if the file exists)")
        p.add_argument("--host", default=host, help=f"bind host (default: {host})")
        p.add_argument("--port", type=int, default=8000, help="bind port (default: 8000)")
        p.add_argument("--reload", action=argparse.BooleanOptionalAction, default=reload_default, help="restart the server when files change")
        p.add_argument("--reload-dir", action="append", default=None, metavar="DIR", help="directory to watch (repeatable; default: the app directory)")
        p.add_argument("--reload-include", action="append", default=None, metavar="GLOB", help="file name pattern to watch (repeatable; default: *.py)")
        p.add_argument("--reload-exclude", action="append", default=None, metavar="GLOB", help="file or directory name pattern to ignore (repeatable)")
        p.add_argument("--reload-interval", type=float, default=0.5, metavar="SECONDS", help="how often to check for changes (default: 0.5)")
        p.add_argument("--workers", type=int, default=None, help="number of worker processes (not with --reload)")
        p.add_argument("--log-level", default=None, choices=["critical", "error", "warning", "info", "debug", "trace"])
        p.add_argument("--access-log", action=argparse.BooleanOptionalAction, default=True, help="the server's own access log (default: on); turn it off when the app writes one, as it does with JSON logs")
        p.add_argument("--root-path", default="", help="ASGI root_path when served behind a proxy under a sub-path")
        p.add_argument("--proxy-headers", action=argparse.BooleanOptionalAction, default=True, help="trust X-Forwarded-* headers (default: on)")
        p.add_argument("--app-dir", default=".", help="directory to import the app from (default: current directory)")
        p.add_argument("--factory", action="store_true", help="treat the import string as a factory that returns the app")
        p.add_argument("--profile", default=None, metavar="NAMES", help="active config profiles, comma-separated (sets CHEEMA_PROFILE)")
        p.add_argument("--banner", action=argparse.BooleanOptionalAction, default=None, help="print the startup banner (default: on, unless CHEEMA_BANNER is set or JSON logs are on; --banner prints it with JSON logs too)")
        if name == "run":
            p.add_argument("--production", action="store_true", help="turn production mode on (sets CHEEMA_ENV=production): a startup check that warns about unsafe settings (the app refuses to start on them only if its SecurityPolicy says so)")
    return parser


def _package_version() -> str:
    from . import __version__

    return __version__


def load_app(app_ref: str, *, app_dir: str = ".", factory: bool = False):
    """Import ``module:attr`` from ``app_dir`` and return the app (calling it when ``factory``)."""
    module_name, _, attr = app_ref.partition(":")
    path = os.path.abspath(app_dir)
    if path not in sys.path:
        sys.path.insert(0, path)
    module = importlib.import_module(module_name)
    obj = module
    for part in (attr or "app").split("."):
        obj = getattr(obj, part)
    return obj() if factory else obj


def write_openapi(args: argparse.Namespace, app_ref: str) -> int:
    try:
        app = load_app(app_ref, app_dir=args.app_dir, factory=args.factory)
    except (ImportError, AttributeError) as exc:
        print(f"cheema: could not load {app_ref}: {exc}", file=sys.stderr)
        return 1
    openapi = getattr(app, "openapi", None)
    if not callable(openapi):
        print(f"cheema: {app_ref} is not a Cheema app (it has no openapi() method)", file=sys.stderr)
        return 1
    text = json.dumps(openapi(), indent=args.indent or None, ensure_ascii=False)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    else:
        sys.stdout.write(text + "\n")
    return 0


def run_worker(args: argparse.Namespace, app_ref: str) -> int:
    try:
        app = load_app(app_ref, app_dir=args.app_dir, factory=args.factory)
    except (ImportError, AttributeError) as exc:
        print(f"cheema: could not load {app_ref}: {exc}", file=sys.stderr)
        return 1
    queues = dict(getattr(app, "job_queues", None) or {})
    brokers = dict(getattr(app, "brokers", None) or {})
    schedulers = dict(getattr(app, "schedulers", None) or {})
    if not queues and not brokers and not schedulers:
        print(f"cheema: {app_ref} has no job queues, brokers or schedulers; add one with app.add_job_queue(queue), app.add_broker(broker) or app.add_scheduler()", file=sys.stderr)
        return 1
    names = list(dict.fromkeys(args.queue or queues))
    unknown = [n for n in names if n not in queues]
    if unknown:
        print(f"cheema: no job queue named {', '.join(unknown)} (the app has: {', '.join(queues) or 'none'})", file=sys.stderr)
        return 1
    broker_names = list(dict.fromkeys(args.broker or brokers))
    unknown = [n for n in broker_names if n not in brokers]
    if unknown:
        print(f"cheema: no broker named {', '.join(unknown)} (the app has: {', '.join(brokers) or 'none'})", file=sys.stderr)
        return 1
    scheduler_names = list(dict.fromkeys(args.scheduler or schedulers))
    unknown = [n for n in scheduler_names if n not in schedulers]
    if unknown:
        print(f"cheema: no scheduler named {', '.join(unknown)} (the app has: {', '.join(schedulers) or 'none'})", file=sys.stderr)
        return 1
    if args.burst and not queues:
        print("cheema: --burst runs job queues, and this app has none", file=sys.stderr)
        return 1
    if args.concurrency is not None and args.concurrency < 1:
        print("cheema: --concurrency must be at least 1", file=sys.stderr)
        return 1
    for queue_name in queues:
        if args.burst or queue_name not in names:
            app._job_queue_workers[queue_name] = False
        else:
            app._job_queue_workers[queue_name] = args.concurrency if args.concurrency is not None else True
    for broker_name in brokers:
        app._broker_consume[broker_name] = not args.burst and broker_name in broker_names
    for scheduler_name in schedulers:
        app._scheduler_run[scheduler_name] = not args.burst and scheduler_name in scheduler_names
    running = [f"job queue {n}" for n in names] + ([] if args.burst else [f"broker {n}" for n in broker_names] + [f"scheduler {n}" for n in scheduler_names])
    return asyncio.run(_worker_main(app, queues, names, burst=args.burst, running=running))


async def _worker_main(app, queues: dict, names: list[str], *, burst: bool, running: "list[str] | None" = None) -> int:
    # No HTTP is served here, so production mode's HTTP checks don't apply.
    app._security_checked = True
    await app._run_startup()
    try:
        if burst:
            total = 0
            for queue_name in names:
                total += await queues[queue_name].run_until_empty()
            print(f"cheema: ran {total} job(s)", file=sys.stderr, flush=True)
            return 0
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError, ValueError):  # pragma: no cover - Windows
                signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
        print(f"cheema: worker running {', '.join(running or names)}; press Ctrl+C to stop", file=sys.stderr, flush=True)
        await stop.wait()
        print("cheema: stopping workers (running jobs get time to finish)", file=sys.stderr, flush=True)
        return 0
    finally:
        await app._run_shutdown()


def _server_argv(args: argparse.Namespace, app_ref: str) -> list[str]:
    argv = [sys.executable, "-m", "cheema", "run", app_ref, "--no-reload", "--host", args.host, "--port", str(args.port), "--app-dir", args.app_dir]
    if args.log_level:
        argv += ["--log-level", args.log_level]
    if args.root_path:
        argv += ["--root-path", args.root_path]
    if not args.proxy_headers:
        argv.append("--no-proxy-headers")
    if not args.access_log:
        argv.append("--no-access-log")
    if args.factory:
        argv.append("--factory")
    return argv


def serve(args: argparse.Namespace, app_ref: str) -> int:
    try:
        import uvicorn
    except ImportError:
        print('cheema: serving needs uvicorn. Install it with: pip install "py-cheema-api[server]"', file=sys.stderr)
        return 1
    kwargs = {
        "host": args.host,
        "port": args.port,
        "root_path": args.root_path,
        "proxy_headers": args.proxy_headers,
        "app_dir": args.app_dir,
        "factory": args.factory,
    }
    if args.workers:
        kwargs["workers"] = args.workers
    if args.log_level:
        kwargs["log_level"] = args.log_level
    if not args.access_log:
        kwargs["access_log"] = False
    uvicorn.run(app_ref, **kwargs)
    return 0


def run_cli_command(args: argparse.Namespace, app_ref: str) -> int:
    from .commands import run_command

    try:
        app = load_app(app_ref, app_dir=args.app_dir, factory=args.factory)
    except (ImportError, AttributeError) as exc:
        print(f"cheema: could not load {app_ref}: {exc}", file=sys.stderr)
        return 1
    return run_command(app, args.name, list(args.args or ()))


def run_mcp(args: argparse.Namespace, app_ref: str) -> int:
    from .mcp.stdio import check_report, message_streams, pick_server, serve_stdio

    if not args.check:
        os.environ.setdefault("CHEEMA_BANNER", "0")
    # standard output carries only MCP messages: anything else that is printed or logged goes to stderr
    with nullcontext((sys.stdin, sys.stdout)) if args.check else message_streams() as (reader, writer):
        try:
            app = load_app(app_ref, app_dir=args.app_dir, factory=args.factory)
        except (ImportError, AttributeError) as exc:
            print(f"cheema: could not load {app_ref}: {exc}", file=sys.stderr)
            return 1
        try:
            server = pick_server(app, args.path)
        except LookupError as exc:
            print(f"cheema: {exc}", file=sys.stderr)
            return 1
        if args.check:
            try:
                lines, warnings = check_report(server)
            except ValueError as exc:
                print(f"cheema: error: {exc}", file=sys.stderr)
                return 1
            for line in lines:
                print(line)
            for warning in warnings:
                print(f"warning: {warning}")
            if not warnings:
                print("no warnings")
            return 0
        token = None
        if args.token_env:
            token = os.environ.get(args.token_env)
            if not token:
                print(f"cheema: the environment variable {args.token_env} is empty or not set", file=sys.stderr)
                return 1
        try:
            return asyncio.run(serve_stdio(app, server, token=token, stdin=reader, stdout=writer))
        except KeyboardInterrupt:
            return 0


def run_security(args: argparse.Namespace, app_ref: str) -> int:
    try:
        app = load_app(app_ref, app_dir=args.app_dir, factory=args.factory)
    except (ImportError, AttributeError) as exc:
        print(f"cheema: could not load {app_ref}: {exc}", file=sys.stderr)
        return 1
    report = getattr(app, "security_report", None)
    if not callable(report):
        print(f"cheema: {app_ref} is not a Cheema app", file=sys.stderr)
        return 1
    from .production import SecurityPolicy

    findings = report(SecurityPolicy.strict()) if args.strict else report()
    errors = [f for f in findings if f.level == "error"]
    for f in findings:
        print(f"{f.level}: {f}")
    if not findings:
        print("no problems found")
    mode = "on" if app.production else "off"
    print(f"{len(errors)} error(s), {len(findings) - len(errors)} warning(s); production mode is {mode} for this environment")
    return 1 if errors else 0


def run_migrate(args: argparse.Namespace, app_ref: str) -> int:
    from .migrations import MigrationError, Migrations

    try:
        app = load_app(app_ref, app_dir=args.app_dir, factory=args.factory)
    except (ImportError, AttributeError) as exc:
        print(f"cheema: could not load {app_ref}: {exc}", file=sys.stderr)
        return 1
    migrations = getattr(app, "migrations", None)
    if migrations is None or args.dir or args.database:
        migrations = Migrations(args.dir or "migrations", database=args.database or "main").bind(app)
    try:
        if args.action == "up":
            done = asyncio.run(migrations.migrate(to=args.to))
            print(f"applied {len(done)} migration(s)" + (": " + ", ".join(f"V{v}" for v in done) if done else ", the database is up to date"))
        elif args.action == "down":
            done = asyncio.run(migrations.rollback(to=args.to, steps=args.steps))
            print(f"undid {len(done)} migration(s)" + (": " + ", ".join(f"V{v}" for v in done) if done else ""))
        elif args.action == "status":
            rows = asyncio.run(migrations.status())
            if args.json:
                print(json.dumps(rows, indent=2, default=str))
            else:
                for r in rows:
                    print(f"V{r['version']:<5} {r['state']:<8} {r['name']:<40} {r['applied_at'] or ''}")
                if not rows:
                    print("no migrations found")
        elif args.action == "validate":
            asyncio.run(migrations.validate())
            print("migrations match the database")
        else:
            result = asyncio.run(migrations.repair())
            print(f"updated checksums: {result['checksums_updated'] or 'none'}; forgot: {result['forgotten'] or 'none'}")
    except MigrationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "profile", None):
        os.environ["CHEEMA_PROFILE"] = args.profile
    app_ref = _normalize_app_ref(args.app) if args.app else _detect_app(args.app_dir)
    if app_ref is None:
        parser.error("no app given and no main.py, app.py or api.py found; pass one like: cheema dev main:app")
    if args.command == "openapi":
        return write_openapi(args, app_ref)
    if args.command == "worker":
        return run_worker(args, app_ref)
    if args.command == "cmd":
        return run_cli_command(args, app_ref)
    if args.command == "migrate":
        return run_migrate(args, app_ref)
    if args.command == "mcp":
        return run_mcp(args, app_ref)
    if args.command == "security":
        return run_security(args, app_ref)
    if args.command == "dev":
        # Production mode refuses to start under the reloading development server.
        os.environ["CHEEMA_DEV_SERVER"] = "1"
    elif getattr(args, "production", False):
        os.environ["CHEEMA_ENV"] = "production"
    if args.banner is not None:
        os.environ["CHEEMA_BANNER"] = "always" if args.banner else "0"  # asked for: with JSON logs too
    else:
        os.environ.setdefault("CHEEMA_BANNER", "1")
    if args.reload and args.workers and args.workers > 1:
        parser.error("--reload and --workers can't be used together")
    if args.reload:
        if not args.reload_interval >= 0:
            parser.error("--reload-interval can't be negative")
        watch_dirs = args.reload_dir or [args.app_dir]
        excludes = (*DEFAULT_RELOAD_EXCLUDES, *(args.reload_exclude or ()))
        watcher = FileWatcher(watch_dirs, includes=args.reload_include or DEFAULT_RELOAD_INCLUDES, excludes=excludes)
        print(f"cheema: serving {app_ref} on http://{args.host}:{args.port} with reload (watching {', '.join(watcher.directories)})", file=sys.stderr, flush=True)
        _stop_on_signals()
        return run_with_reload(_server_argv(args, app_ref), watcher, interval=args.reload_interval)
    return serve(args, app_ref)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
