"""Custom ``cheema cmd`` commands added with ``@app.command()``."""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import pathlib
import sys
import typing
from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence

__all__ = ["CLICommand", "run_command"]

_TRUE = ("1", "true", "yes", "on", "y")
_FALSE = ("0", "false", "no", "off", "n")


def _to_bool(text: str) -> bool:
    value = text.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise argparse.ArgumentTypeError(f"expected yes or no, got {text!r}")


def _converter(annotation: Any) -> tuple[Callable[[str], Any], bool]:
    """A function turning one command-line word into the annotated type, and whether it's a list."""
    if annotation is inspect.Parameter.empty or annotation is Any:
        return str, False
    origin = typing.get_origin(annotation)
    args = [a for a in typing.get_args(annotation) if a is not type(None)]
    if origin is typing.Union or (origin is not None and str(origin) == "<class 'types.UnionType'>"):
        if len(args) == 1:
            return _converter(args[0])
        return str, False
    if origin in (list, tuple, set, Sequence) or annotation in (list, tuple, set):
        inner = args[0] if args else str
        return _converter(inner)[0], True
    if annotation is bool:
        return _to_bool, False
    if annotation in (int, float, str):
        return annotation, False
    if annotation is pathlib.Path or (isinstance(annotation, type) and issubclass(annotation, pathlib.PurePath)):
        return annotation, False
    return str, False


@dataclass
class CLICommand:
    name: str
    fn: Callable[..., Any]
    help: str
    startup: bool = True

    @classmethod
    def from_function(cls, fn: Callable[..., Any], *, name: Optional[str] = None, help: Optional[str] = None, startup: bool = True) -> "CLICommand":
        cmd_name = name or fn.__name__.replace("_", "-")
        if not cmd_name or cmd_name.startswith("-") or " " in cmd_name:
            raise ValueError(f"invalid command name {cmd_name!r}")
        doc = help if help is not None else (inspect.getdoc(fn) or "")
        cmd = cls(cmd_name, fn, doc, bool(startup))
        cmd.parser()  # fail now on a signature it can't map
        return cmd

    @property
    def summary(self) -> str:
        return self.help.strip().split("\n\n", 1)[0].replace("\n", " ")

    def _params(self) -> list[inspect.Parameter]:
        return [p for p in inspect.signature(self.fn).parameters.values()]

    def parser(self) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(prog=f"cheema cmd {self.name}", description=self.help or None, formatter_class=argparse.RawDescriptionHelpFormatter)
        try:
            hints = typing.get_type_hints(self.fn)
        except Exception:
            hints = {}
        def shown(default: Any) -> str:
            return repr(default).replace("%", "%%")  # argparse fills in %(name)s in help texts

        for p in self._params():
            if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
                raise TypeError(f"command {self.name!r}: *args and **kwargs can't become command-line arguments")
            if p.name == "app":
                continue
            annotation = hints.get(p.name, p.annotation)
            convert, many = _converter(annotation)
            flag = "--" + p.name.replace("_", "-")
            if p.default is inspect.Parameter.empty:
                if many:
                    parser.add_argument(p.name, type=convert, nargs="+", metavar=p.name.upper())
                else:
                    parser.add_argument(p.name, type=convert, metavar=p.name.upper())
            elif annotation is bool or isinstance(p.default, bool) and convert in (str, _to_bool):
                parser.add_argument(flag, dest=p.name, action=argparse.BooleanOptionalAction, default=p.default)
            elif many:
                parser.add_argument(flag, dest=p.name, type=convert, action="append", default=None, metavar=p.name.upper(), help=f"repeatable (default: {shown(p.default)})")
            else:
                parser.add_argument(flag, dest=p.name, type=convert, default=p.default, metavar=p.name.upper(), help=f"default: {shown(p.default)}")
        return parser

    def bind(self, argv: Sequence[str], app: Any) -> dict[str, Any]:
        ns = vars(self.parser().parse_args(list(argv)))
        kwargs: dict[str, Any] = {}
        for p in self._params():
            if p.name == "app":
                kwargs["app"] = app
            elif p.name in ns:
                value = ns[p.name]
                if value is None and p.default is not inspect.Parameter.empty:
                    value = p.default
                kwargs[p.name] = value
        return kwargs


def _print_result(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        return 0 if value else 1
    if isinstance(value, int):
        return value
    if isinstance(value, (dict, list, tuple)):
        from .response import dumps_json

        try:
            print(dumps_json(value))
        except Exception:
            print(json.dumps(value, default=str, indent=2))
        return 0
    print(value)
    return 0


async def _call(fn: Callable[..., Any], kwargs: dict[str, Any]) -> Any:
    if inspect.iscoroutinefunction(fn):
        return await fn(**kwargs)
    value = await asyncio.to_thread(fn, **kwargs)
    if inspect.isawaitable(value):
        value = await value
    return value


async def _run(app: Any, cmd: CLICommand, kwargs: dict[str, Any]) -> Any:
    if not cmd.startup:
        return await _call(cmd.fn, kwargs)
    for name in getattr(app, "_job_queues", {}):
        app._job_queue_workers[name] = False
    for name in getattr(app, "_brokers", {}):
        app._broker_consume[name] = False
    for name in getattr(app, "_schedulers", {}):
        app._scheduler_run[name] = False
    app._run_after_startup = False
    if getattr(app, "banner", None) is None:
        app.banner = False
    # No HTTP is served here, so production mode's HTTP checks don't apply.
    app._security_checked = True
    await app._run_startup()
    try:
        return await _call(cmd.fn, kwargs)
    finally:
        await app._run_shutdown()


def run_command(app: Any, name: Optional[str], argv: Sequence[str], *, prog: str = "cheema cmd") -> int:
    """Run the command ``name`` of ``app`` with the words ``argv``. Returns the exit code."""
    commands = dict(getattr(app, "commands", None) or {})
    if not name or name in ("-h", "--help"):
        if not commands:
            print(f"{prog}: this app has no commands; add one with @app.command()", file=sys.stderr)
            return 1 if not name else 0
        print("Commands:")
        width = max(len(n) for n in commands)
        for cmd_name, cmd in sorted(commands.items()):
            print(f"  {cmd_name.ljust(width)}  {cmd.summary}".rstrip())
        print(f"\nRun '{prog} NAME --help' for a command's options.")
        return 0
    cmd = commands.get(name)
    if cmd is None:
        print(f"{prog}: no command named {name!r} (the app has: {', '.join(sorted(commands)) or 'none'})", file=sys.stderr)
        return 1
    try:
        kwargs = cmd.bind(argv, app)
    except SystemExit as exc:
        return int(exc.code or 0)
    try:
        value = asyncio.run(_run(app, cmd, kwargs))
    except KeyboardInterrupt:
        print(f"{prog}: {name} interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        import traceback

        traceback.print_exc()
        print(f"{prog}: {name} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return _print_result(value)
