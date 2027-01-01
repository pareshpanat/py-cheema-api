import os
import pathlib
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.request

import pytest

from cheema import Cheema, cli
from cheema.banner import should_show_banner
from cheema.commands import run_command
from cheema.logs import LOG_FORMATS

ENV = {**os.environ, "PYTHONPATH": str(pathlib.Path(__file__).resolve().parent.parent)}
APP = """
import os, sys
from cheema import Cheema
app = Cheema()

@app.get("/pid")
def pid():
    return {"pid": os.getpid()}
"""


def _run(*args, cwd):
    return subprocess.run([sys.executable, "-m", "cheema", *args], cwd=cwd, capture_output=True, text=True, timeout=60, env=ENV)


def test_percent_signs_in_a_commands_defaults(capsys):
    app = Cheema()

    @app.command(startup=False)
    def report(fmt: str = "%Y-%m-%d", tags: list[str] = ["100%"]):  # noqa: B006
        return f"{fmt} {tags}"

    assert run_command(app, "report", ["--help"]) == 0
    shown = capsys.readouterr().out
    assert "'%Y-%m-%d'" in shown and "['100%']" in shown
    assert run_command(app, "report", []) == 0
    assert capsys.readouterr().out == "%Y-%m-%d ['100%']\n"


def test_every_json_format_hides_the_default_banner(monkeypatch):
    def app(log_format, banner=None):
        made = Cheema(banner=banner)
        made.log_format = log_format
        return made

    monkeypatch.setenv("CHEEMA_BANNER", "1")
    assert should_show_banner(app(None))
    assert not any(should_show_banner(app(f)) for f in LOG_FORMATS)
    assert should_show_banner(app("json", banner=True))
    monkeypatch.setenv("CHEEMA_BANNER", "always")
    assert should_show_banner(app("json")) and not should_show_banner(app("json", banner=False))


@pytest.mark.parametrize("args", [["cmd", "--app", "nomod:app", "x"], ["migrate", "status", "--app", "nomod:app"], ["openapi", "nomod:app"]])
def test_an_app_that_isnt_found_is_one_line(args, tmp_path):
    done = _run(*args, cwd=tmp_path)
    assert done.returncode == 1
    assert "could not load nomod:app" in done.stderr and "Traceback" not in done.stderr


def test_server_options_reach_uvicorn(monkeypatch, tmp_path):
    uvicorn = pytest.importorskip("uvicorn")
    (tmp_path / "main.py").write_text(APP)
    seen = []
    monkeypatch.setattr(uvicorn, "run", lambda ref, **kwargs: seen.append(kwargs))
    for name in ("CHEEMA_BANNER", "CHEEMA_DEV_SERVER", "CHEEMA_ENV"):
        monkeypatch.setenv(name, "")  # so that what main() sets is undone
    for extra in ([], ["--no-access-log"], ["--banner"]):
        assert cli.main(["run", "main:app", "--app-dir", str(tmp_path), *extra]) == 0
    assert "access_log" not in seen[0] and seen[1]["access_log"] is False
    assert os.environ["CHEEMA_BANNER"] == "always"
    args = cli.build_parser().parse_args(["dev", "main:app", "--no-access-log"])
    assert "--no-access-log" in cli._server_argv(args, "main:app")


class _Proc:
    code = None

    def poll(self):
        return self.code

    def terminate(self):
        self.code = -15

    def wait(self, timeout=None):
        return self.code


def test_the_reloader_never_leaves_its_server_behind(tmp_path):
    procs = []

    def popen(command):
        procs.append(_Proc())
        return procs[-1]

    def sleep(seconds):
        raise ValueError("sleep length must be non-negative")

    with pytest.raises(ValueError):
        cli.run_with_reload(["serve"], cli.FileWatcher([str(tmp_path)]), popen=popen, sleep=sleep)
    assert procs[0].code == -15
    with pytest.raises(SystemExit):
        cli.main(["dev", "main:app", "--app-dir", str(tmp_path), "--reload-interval", "-1"])


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_json_logs_and_readiness_on_a_real_server(tmp_path):
    pytest.importorskip("uvicorn")
    with socket.socket() as a, socket.socket() as b:
        a.bind(("127.0.0.1", 0))
        b.bind(("127.0.0.1", 0))
        port, admin = a.getsockname()[1], b.getsockname()[1]
    (tmp_path / "main.py").write_text(f"""
import asyncio
from cheema import Cheema
app = Cheema(log_format="json", redact_secrets=True)
app.add_actuator(port={admin})
slow = asyncio.Event()

@app.get("/slow")
async def hold():
    asyncio.get_running_loop().call_later(0.5, slow.set)
    await slow.wait()
    return 1

@app.get("/x")
async def x():
    return 1
""")

    def get(at, path):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{at}{path}", timeout=5) as reply:
                return reply.status
        except urllib.error.HTTPError as exc:
            return exc.code
        except OSError:
            return None

    out = open(tmp_path / "out", "w+")
    proc = subprocess.Popen(
        [sys.executable, "-m", "cheema", "run", "main:app", "--host", "127.0.0.1", "--port", str(port), "--no-access-log", "--banner"],
        cwd=tmp_path, stdout=out, stderr=subprocess.PIPE, text=True, env=ENV,
    )
    try:
        for _ in range(200):
            if get(port, "/x?password=hunter2secret") == 200:
                break
            threading.Event().wait(0.05)
        assert get(admin, "/actuator/health/readiness") == 200
        running = threading.Thread(target=get, args=(port, "/slow"))
        running.start()
        threading.Event().wait(0.15)
        proc.terminate()
        codes = set()
        for _ in range(20):
            codes.add(get(admin, "/actuator/health/readiness"))
            if 503 in codes:
                break
            threading.Event().wait(0.02)
        running.join()
    finally:
        proc.terminate()
        stderr = proc.communicate(timeout=20)[1]
    assert 503 in codes  # while the slow request was still running
    out.seek(0)
    text = out.read()
    out.close()
    assert text and all(line.startswith("{") for line in text.splitlines())
    assert "hunter2secret" not in text + stderr and "Logging error" not in stderr
    assert "on py-cheema-api" in stderr  # the banner, as asked for
