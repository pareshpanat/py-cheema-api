import asyncio
import json
import pathlib

import pytest

from cheema import Cheema, CLICommand, TestClient, cli
from cheema.banner import DEFAULT_BANNER, render_banner, should_show_banner
from cheema.commands import run_command

# -- banner -------------------------------------------------------------------------------------


def test_banner_off_by_default_and_env_turns_it_on(monkeypatch):
    app = Cheema(title="shop", version="2.3.0")
    monkeypatch.delenv("CHEEMA_BANNER", raising=False)
    assert not should_show_banner(app)
    monkeypatch.setenv("CHEEMA_BANNER", "1")
    assert should_show_banner(app)
    monkeypatch.setenv("CHEEMA_BANNER", "0")
    assert not should_show_banner(app)
    assert should_show_banner(Cheema(banner=True))
    monkeypatch.setenv("CHEEMA_BANNER", "1")
    assert not should_show_banner(Cheema(banner=False))


def test_banner_text_and_placeholders(tmp_path):
    app = Cheema(title="shop", version="2.3.0", banner="== ${app.title} ${app.version} ${unknown} ==\n")
    assert render_banner(app).strip() == "== shop 2.3.0 ${unknown} =="
    path = tmp_path / "banner.txt"
    path.write_text("from a file: ${app.title}")
    assert render_banner(Cheema(title="x", banner=str(path))).strip() == "from a file: x"
    assert render_banner(Cheema(banner=lambda app: f"hi {app.title}")).strip().startswith("hi ")
    default = render_banner(Cheema(title="shop", version="2.3.0", banner=True))
    assert "shop 2.3.0 on py-cheema-api" in default
    assert "${" in DEFAULT_BANNER


def test_banner_printed_once_at_startup(capsys):
    app = Cheema(title="shop", banner="BANNER ${app.title}\n")

    @app.get("/")
    async def home():
        return "ok"

    with TestClient(app) as c:
        assert c.get("/").status_code == 200
    err = capsys.readouterr().err
    assert err.count("BANNER shop") == 1


# -- after_startup ------------------------------------------------------------------------------


def test_after_startup_runs_last_and_gets_the_app():
    app = Cheema()
    order = []

    @app.on_event("startup")
    async def first():
        order.append("startup")

    @app.after_startup
    async def ready(app_arg):
        order.append(("after", app_arg is app))

    @app.after_startup()
    def plain():
        order.append("plain")

    with TestClient(app):
        pass
    assert order == ["startup", ("after", True), "plain"]
    assert any(s["step"] == "after_startup" for s in app.startup_info["steps"])


def test_after_startup_error_fails_startup():
    app = Cheema()

    @app.after_startup
    async def boom():
        raise RuntimeError("no warm-up")

    with pytest.raises(Exception, match="no warm-up"):
        with TestClient(app):
            pass


def test_background_after_startup_is_cancelled_at_shutdown():
    app = Cheema()
    state = {}

    @app.after_startup(background=True)
    async def warm():
        state["started"] = True
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise

    @app.after_startup(background=True)
    async def broken():
        raise ValueError("bad")

    @app.get("/")
    async def home():
        await asyncio.sleep(0.01)
        return "ok"

    with TestClient(app) as c:
        assert c.get("/").status_code == 200
    assert state == {"started": True, "cancelled": True}


# -- commands -----------------------------------------------------------------------------------


def _app():
    app = Cheema()
    seen = {}

    @app.on_event("startup")
    async def started():
        seen["started"] = True

    @app.after_startup
    def not_for_commands():
        seen["after"] = True

    @app.command()
    def seed_users(count: int, *, admin: bool = False, prefix: str = "user", tags: list[str] = ["a"], app=None):
        """Add test users.

        More text here."""
        seen["args"] = (count, admin, prefix, tags, app is not None and seen.get("started"))
        return {"made": count}

    @app.command("ping", help="say pong", startup=False)
    async def ping():
        return "pong"

    @app.command
    def exit_code(code: int = 3):
        return code

    @app.command()
    def fail():
        raise RuntimeError("nope")

    @app.command()
    def where(path: pathlib.Path, ratio: float = 0.5):
        return f"{type(path).__name__} {ratio}"

    return app, seen


def test_command_names_and_help():
    app, _ = _app()
    assert sorted(app.commands) == ["exit-code", "fail", "ping", "seed-users", "where"]
    cmd = app.commands["seed-users"]
    assert isinstance(cmd, CLICommand) and cmd.summary == "Add test users."
    assert app.commands["ping"].help == "say pong"
    with pytest.raises(ValueError):
        app.command("ping")(lambda: None)
    with pytest.raises(TypeError):
        app.command()(lambda *a: None)


def test_run_command_parses_and_starts_app(capsys):
    app, seen = _app()
    assert run_command(app, "seed-users", ["5", "--admin", "--prefix", "x", "--tags", "b", "--tags", "c"]) == 0
    assert seen["args"] == (5, True, "x", ["b", "c"], True)
    assert "after" not in seen
    assert json.loads(capsys.readouterr().out) == {"made": 5}
    seen.clear()
    assert run_command(app, "seed-users", ["2"]) == 0
    assert seen["args"] == (2, False, "user", ["a"], True)


def test_run_command_results_and_errors(capsys):
    app, seen = _app()
    assert run_command(app, "ping", []) == 0 and "started" not in seen
    assert capsys.readouterr().out.strip() == "pong"
    assert run_command(app, "exit-code", []) == 3
    assert run_command(app, "exit-code", ["--code", "0"]) == 0
    assert run_command(app, "fail", []) == 1
    assert "fail failed: RuntimeError: nope" in capsys.readouterr().err
    assert run_command(app, "where", ["/tmp", "--ratio", "2"]) == 0
    assert "Path 2.0" in capsys.readouterr().out
    assert run_command(app, "seed-users", ["not-a-number"]) == 2
    assert run_command(app, "missing", []) == 1
    assert run_command(app, None, []) == 0
    out = capsys.readouterr()
    assert "seed-users  Add test users." in out.out and "no command named 'missing'" in out.err
    assert run_command(Cheema(), None, []) == 1


def test_cli_cmd_and_banner_flag(tmp_path, capsys, monkeypatch):
    (tmp_path / "cmdapp.py").write_text(
        "from cheema import Cheema\n"
        "app = Cheema()\n"
        "@app.command()\n"
        "def hello(name: str, loud: bool = False):\n"
        "    '''Greet someone.'''\n"
        "    text = f'hello {name}'\n"
        "    return text.upper() if loud else text\n"
    )
    assert cli.main(["cmd", "--app", "cmdapp:app", "--app-dir", str(tmp_path), "hello", "ana", "--loud"]) == 0
    assert capsys.readouterr().out.strip() == "HELLO ANA"
    assert cli.main(["cmd", "--app", "cmdapp:app", "--app-dir", str(tmp_path)]) == 0
    assert "hello  Greet someone." in capsys.readouterr().out
    args = cli.build_parser().parse_args(["run", "main:app", "--no-banner"])
    assert args.banner is False
