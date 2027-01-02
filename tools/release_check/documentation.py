"""What the docs say against what the code does: signatures, exports, the tutorial and the version."""
from __future__ import annotations

import ast
import inspect
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterator

from tools.release_check.common import ROOT, environment

sys.path.insert(0, str(ROOT))

import cheema  # noqa: E402

REFERENCE = ROOT / "docs" / "api-reference.md"


def signatures(text: str) -> Iterator[tuple[str, str]]:
    """``name`` and ``arguments`` of every `name(arguments)` that starts a list item or a table row."""
    for code in re.findall(r"^(?:\s*-|\|) `([A-Za-z_]\w*\([^`]*\)[^`]*)`", text, re.M):
        name, _, rest = code.partition("(")
        depth = 1
        for end, char in enumerate(rest):
            depth += {"(": 1, "[": 1, "{": 1, ")": -1, "]": -1, "}": -1}.get(char, 0)
            if not depth:
                yield name, rest[:end]
                break


def check_printed_signatures() -> None:
    """Every signature in the API reference has the code's arguments, in its order, with its defaults"""
    wrong = []
    for name, arguments in signatures(REFERENCE.read_text(encoding="utf-8")):
        target = getattr(cheema, name, None)
        if target is None or "=" not in arguments or "..." in arguments or "\u2026" in arguments:
            continue  # not one of ours, or a short form
        try:
            printed = ast.parse(f"def f({arguments}): pass").body[0].args  # type: ignore[attr-defined]
            real = inspect.signature(target).parameters
        except (SyntaxError, TypeError, ValueError):
            continue  # a call with values, not a signature
        positional = [*printed.posonlyargs, *printed.args]
        names = [a.arg for a in [*positional, *printed.kwonlyargs]]
        if names[0] != next(iter(real), None) or (len(names) == 1 and len(real) > 1):
            continue  # an example with the arguments it is about
        defaults = dict(zip([a.arg for a in reversed(positional)], reversed(printed.defaults)))
        defaults |= {a.arg: d for a, d in zip(printed.kwonlyargs, printed.kw_defaults) if d is not None}
        open_ended = any(p.kind is p.VAR_KEYWORD for p in real.values())
        for argument in [*positional, *printed.kwonlyargs]:
            parameter = real.get(argument.arg)
            if parameter is None:
                if not open_ended:
                    wrong.append(f"{name}({argument.arg}=): no such argument")
                continue
            if parameter.kind is parameter.KEYWORD_ONLY and argument in positional:
                wrong.append(f"{name}({argument.arg}=): only works by name, so a * belongs in front of it")
            default = defaults.get(argument.arg)
            try:
                value = ast.literal_eval(default) if default is not None else inspect.Parameter.empty
            except ValueError:
                continue
            if value is not inspect.Parameter.empty and isinstance(parameter.default, (int, float, str, bool, type(None))) and value != parameter.default:
                wrong.append(f"{name}({argument.arg}={value!r}): the default is {parameter.default!r}")
    constructor = re.search(r"Constructor:\s*```python\n(.*?)```", REFERENCE.read_text(encoding="utf-8"), re.S)
    assert constructor, "the reference has no constructor of Cheema"
    printed_names = set(re.findall(r"(\w+)=", constructor[1]))
    wrong += [f"Cheema({name}=): isn't in the constructor" for name in inspect.signature(cheema.Cheema).parameters if name not in printed_names]
    assert not wrong, "\n".join(wrong)


def check_exports() -> None:
    """The list of exports in the API reference is what the package exports"""
    text = REFERENCE.read_text(encoding="utf-8").split("## Package Exports")[1].split("\n## ")[0]
    listed, exported = set(re.findall(r"`(\w+)`", text)), set(cheema.__all__) - {"__version__"}
    assert listed == exported, f"listed but not exported: {sorted(listed - exported)}; exported but not listed: {sorted(exported - listed)}"


def check_tutorial() -> None:
    """The tutorial's code, typed in from top to bottom, passes the tutorial's own tests"""
    blocks = re.findall(r"```python\n(.*?)```", (ROOT / "docs" / "tutorial.md").read_text(encoding="utf-8"), re.S)
    tests = [b for b in blocks if "def test_" in b]
    assert tests, "the tutorial has no tests"
    first, *more = [b for b in blocks if b not in tests and "pydantic" not in b]
    for block in [b for b in more if "app = Cheema(" in b]:  # it says to put this in place of the first line with app
        first = re.sub(r"^app = Cheema\(.*\)$", block.replace("\\", r"\\"), first, count=1, flags=re.M)
        more.remove(block)
    with tempfile.TemporaryDirectory() as folder:
        Path(folder, "app.py").write_text("\n\n".join([first, *more]), encoding="utf-8")
        Path(folder, "test_app.py").write_text("\n\n".join(tests), encoding="utf-8")
        command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=short"]
        run = subprocess.run(command, cwd=folder, env=environment(), capture_output=True, text=True, timeout=50)
    assert run.returncode == 0, run.stdout[-3000:]


SENTENCES: list[tuple[str, str, str]] = [
    # file, what the line is about, what it must also say
    ("docs/production.md", "| `SecurityPolicy(deny_by_default=True)`", "startup_check"),
    ("docs/deployment.md", "CHEEMA_LOG_FORMAT", "from_env"),
    ("docs/data-and-dashboards.md", "in front of mounted apps", "use_asgi"),
    ("docs/api-reference.md", "`enable_docs_self_host(", "swagger-ui-bundle.js"),
    ("docs/api-reference.md", "`RateLimitMiddleware(", "path"),
]


def check_sentences() -> None:
    """The docs name the version in hand and the conditions that are easy to miss"""
    version: Any = re.search(r'^version = "([^"]+)"', (ROOT / "pyproject.toml").read_text(encoding="utf-8"), re.M)
    wrong = []
    for name in ("README.md", "API_COMPATIBILITY.md"):
        if f"v{version[1]}" not in (ROOT / name).read_text(encoding="utf-8"):
            wrong.append(f"{name} doesn't name v{version[1]}")
    for name, about, also in SENTENCES:
        lines = [line for line in (ROOT / name).read_text(encoding="utf-8").splitlines() if about in line]
        if not any(also in line for line in lines):
            wrong.append(f"{name}: the line on {about} doesn't mention {also}" if lines else f"{name}: nothing on {about}")
    if "doesn't run migrations" in (ROOT / "docs" / "databases.md").read_text(encoding="utf-8"):
        wrong.append("docs/databases.md says there are no migrations")
    assert not wrong, "\n".join(wrong)
