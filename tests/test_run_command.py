import os
import sys
import types

import pytest

from cheema import cli


def test_normalize_app_ref_variants():
    assert cli._normalize_app_ref("main:app") == "main:app"
    assert cli._normalize_app_ref("main") == "main:app"
    assert cli._normalize_app_ref("main.py") == "main:app"
    assert cli._normalize_app_ref("pkg/server.py:api") == "pkg.server:api"


def test_detects_main_py(tmp_path):
    assert cli._detect_app(str(tmp_path)) is None
    (tmp_path / "app.py").write_text("app = None\n")
    assert cli._detect_app(str(tmp_path)) == "app:app"
    (tmp_path / "main.py").write_text("app = None\n")
    assert cli._detect_app(str(tmp_path)) == "main:app"


def _fake_uvicorn(monkeypatch):
    calls = []
    mod = types.ModuleType("uvicorn")
    mod.run = lambda app, **kwargs: calls.append((app, kwargs))
    monkeypatch.setitem(sys.modules, "uvicorn", mod)
    return calls


def test_run_serves_with_uvicorn(monkeypatch):
    calls = _fake_uvicorn(monkeypatch)
    assert cli.main(["run", "main:app", "--port", "9000", "--workers", "2", "--log-level", "warning", "--root-path", "/api"]) == 0
    app_ref, kwargs = calls[0]
    assert app_ref == "main:app"
    assert kwargs["host"] == "0.0.0.0"
    assert kwargs["port"] == 9000
    assert kwargs["workers"] == 2
    assert kwargs["log_level"] == "warning"
    assert kwargs["root_path"] == "/api"


def test_dev_without_reload_uses_local_host(monkeypatch):
    calls = _fake_uvicorn(monkeypatch)
    assert cli.main(["dev", "main:app", "--no-reload"]) == 0
    assert calls[0][1]["host"] == "127.0.0.1"


def test_missing_uvicorn_gives_install_hint(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "uvicorn", None)
    assert cli.main(["run", "main:app"]) == 1
    assert "py-cheema-api[server]" in capsys.readouterr().err


def test_reload_and_workers_conflict():
    with pytest.raises(SystemExit):
        cli.main(["dev", "main:app", "--workers", "2"])


def test_no_app_found_errors(tmp_path):
    with pytest.raises(SystemExit):
        cli.main(["run", "--app-dir", str(tmp_path)])


def test_dev_starts_reload_supervisor(monkeypatch, tmp_path):
    seen = {}

    def fake_run_with_reload(command, watcher, *, interval):
        seen["command"] = command
        seen["dirs"] = watcher.directories
        seen["interval"] = interval
        return 0

    monkeypatch.setattr(cli, "run_with_reload", fake_run_with_reload)
    monkeypatch.setattr(cli, "_stop_on_signals", lambda: None)
    assert cli.main(["dev", "main:app", "--app-dir", str(tmp_path), "--port", "8123", "--reload-interval", "0.1"]) == 0
    cmd = seen["command"]
    assert cmd[:4] == [sys.executable, "-m", "cheema", "run"]
    assert "--no-reload" in cmd and "8123" in cmd
    assert seen["dirs"] == [str(tmp_path)]
    assert seen["interval"] == 0.1


def test_file_watcher_reports_changes(tmp_path):
    src = tmp_path / "main.py"
    src.write_text("a = 1\n")
    (tmp_path / "notes.txt").write_text("ignored")
    cache = tmp_path / "__pycache__"
    cache.mkdir()
    watcher = cli.FileWatcher([str(tmp_path)])
    assert watcher.changes() == []

    src.write_text("a = 22\n")
    assert watcher.changes() == [str(src)]
    (tmp_path / "notes.txt").write_text("still ignored")
    (cache / "x.py").write_text("ignored too")
    assert watcher.changes() == []

    new = tmp_path / "pkg" / "mod.py"
    new.parent.mkdir()
    new.write_text("b = 1\n")
    assert watcher.changes() == [str(new)]
    os.remove(src)
    assert watcher.changes() == [str(src)]


def test_file_watcher_custom_patterns(tmp_path):
    tpl = tmp_path / "index.html"
    tpl.write_text("<p>1</p>")
    watcher = cli.FileWatcher([str(tmp_path)], includes=["*.py", "*.html"])
    tpl.write_text("<p>22</p>")
    assert watcher.changes() == [str(tpl)]


class _FakeProc:
    def __init__(self, argv):
        self.argv = argv
        self.code = None
        self.terminated = False

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated = True
        self.code = -15

    def wait(self, timeout=None):
        return self.code

    def kill(self):  # pragma: no cover - only after a terminate timeout
        self.code = -9


class _ScriptedWatcher:
    def __init__(self, script):
        self.script = list(script)

    def changes(self):
        return self.script.pop(0) if self.script else []


def test_run_with_reload_restarts_on_change_and_stops_on_ctrl_c():
    procs = []
    logs = []
    ticks = {"n": 0}

    def popen(argv):
        proc = _FakeProc(argv)
        procs.append(proc)
        return proc

    def sleep(_):
        ticks["n"] += 1
        if ticks["n"] == 2:
            procs[-1].code = 1  # the new server crashed, e.g. a syntax error
        if ticks["n"] > 4:
            raise KeyboardInterrupt

    watcher = _ScriptedWatcher([["/app/main.py"], [], [], ["/app/main.py"]])
    code = cli.run_with_reload(["serve"], watcher, interval=0, popen=popen, sleep=sleep, log=logs.append)
    assert code == 0
    assert len(procs) == 3
    assert procs[0].terminated
    assert procs[-1].terminated
    assert any("reloading" in line for line in logs)
    assert any("exited with code 1" in line for line in logs)
