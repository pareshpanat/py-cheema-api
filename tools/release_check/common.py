"""What the release checks share: ``Skip``, a real server in a process of its own, and small clients for it.

``__init__.py`` isn't needed; ``__main__.py`` says how the checks are run.
"""
from __future__ import annotations

import base64
import contextlib
import http.client
import importlib
import json as jsonlib
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import textwrap
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

ROOT = Path(__file__).resolve().parents[2]

# Where the real databases and brokers are. The defaults are those of the test suite.
POSTGRES = os.environ.get("CHEEMA_TEST_POSTGRES", "postgresql://test:test@127.0.0.1:5432/test")
MYSQL = os.environ.get("CHEEMA_TEST_MYSQL", "mysql://root:test@127.0.0.1:33061/test")
REDIS = os.environ.get("CHEEMA_TEST_REDIS", "redis://127.0.0.1:6379/0")
RABBITMQ = os.environ.get("CHEEMA_TEST_RABBITMQ", "amqp://guest:guest@127.0.0.1:5673/")
MONGODB = os.environ.get("CHEEMA_TEST_MONGODB", "mongodb://127.0.0.1:27018")


class Skip(Exception):
    """The check can't run here; the text says what is missing."""


def need(*modules: str) -> Any:
    """Import packages that a check uses, or skip it. Gives the last one."""
    found = None
    for name in modules:
        try:
            found = importlib.import_module(name)
        except ImportError:
            raise Skip(f"the package {name} isn't installed") from None
    return found


def need_server(url: str, variable: str) -> None:
    """Skip the check when nothing listens at ``url``."""
    parts = urllib.parse.urlsplit(url)
    try:
        socket.create_connection((parts.hostname or "127.0.0.1", parts.port or 0), timeout=2).close()
    except OSError:
        raise Skip(f"nothing answers at {parts.hostname}:{parts.port} (set {variable})") from None


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_until(true: Callable[[], Any], seconds: float = 10.0, what: str = "") -> Any:
    """Ask until the answer is true, and give it back."""
    end = time.monotonic() + seconds
    while True:
        answer = true()
        if answer:
            return answer
        if time.monotonic() > end:
            raise AssertionError(f"waited {seconds:g} seconds for {what or getattr(true, '__name__', 'it')}")
        time.sleep(0.03)


# -- processes ------------------------------------------------------------------------------------


def environment(**extra: str) -> dict[str, str]:
    """The variables of a child process: it imports this checkout, and no setting of yours reaches it."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CHEEMA_", "APP_", "FEATURE_"))}
    return {**env, "PYTHONPATH": str(ROOT), "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1", "CHEEMA_BANNER": "0", **extra}


def stop(process: subprocess.Popen, seconds: float = 10.0) -> Optional[int]:
    """Ask a process to end, and end it if it doesn't."""
    if process.poll() is None:
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(seconds)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    return process.returncode


def write_app(directory: Any, app_source: str, name: str = "main") -> Path:
    path = Path(directory) / f"{name}.py"
    path.write_text(textwrap.dedent(app_source), encoding="utf-8")
    return path


def cheema(*args: str, cwd: Any, timeout: float = 20.0, stdin: Any = None, **env: str) -> subprocess.CompletedProcess:
    """Run a ``cheema`` command to its end."""
    command = [sys.executable, "-m", "cheema", *args]
    return subprocess.run(command, cwd=cwd, env=environment(**env), capture_output=True, text=True, encoding="utf-8", timeout=timeout, input=stdin)


@contextlib.contextmanager
def background(*args: str, cwd: Any, **env: str) -> Iterator[subprocess.Popen]:
    """A ``cheema`` command that goes on, such as ``worker``. It is stopped at the end; its output is in ``<cwd>/output``."""
    with open(Path(cwd) / "output", "ab") as output:
        process = subprocess.Popen([sys.executable, "-m", "cheema", *args], cwd=cwd, env=environment(**env), stdout=output, stderr=subprocess.STDOUT)
    try:
        yield process
    finally:
        stop(process)


class Server:
    """A running server. ``url, process = server`` works as well."""

    def __init__(self, port: int, process: subprocess.Popen, directory: Path):
        self.port, self.process, self.directory = port, process, directory
        self.url = f"http://127.0.0.1:{port}"

    def __iter__(self) -> Iterator[Any]:
        return iter((self.url, self.process))

    @property
    def output(self) -> str:
        """What it wrote to standard output."""
        return (self.directory / "stdout").read_text(encoding="utf-8", errors="replace")

    @property
    def errors(self) -> str:
        """What it wrote to standard error, where uvicorn's own log goes."""
        return (self.directory / "stderr").read_text(encoding="utf-8", errors="replace")

    def request(self, path: str, method: str = "GET", **kwargs: Any) -> Reply:
        return request(self.url + path, method, **kwargs)


@contextlib.contextmanager
def start_server(app_source: str, *, command: str = "uvicorn", env: Optional[dict[str, str]] = None, files: Optional[dict[str, str]] = None, **options: Any) -> Iterator[Server]:
    """Write ``app_source`` (it makes ``app``) to a file, serve it on a free port, and stop the server at the end.

    ``options`` become the server's own: ``root_path="/api"`` is ``--root-path /api``, ``access_log=False``
    is ``--no-access-log``. ``command="cheema"`` starts ``cheema run`` in place of uvicorn. ``files`` are
    written next to the app.
    """
    need("uvicorn")
    with tempfile.TemporaryDirectory(prefix="cheema-check-") as folder:
        directory = Path(folder)
        write_app(directory, app_source)
        for name, text in (files or {}).items():
            (directory / name).parent.mkdir(parents=True, exist_ok=True)
            (directory / name).write_text(text, encoding="utf-8")
        port = free_port()
        args = ["uvicorn"] if command == "uvicorn" else ["cheema", "run"]
        args += ["main:app", "--host", "127.0.0.1", "--port", str(port)]
        for option, value in options.items():
            flag = option.replace("_", "-")
            if isinstance(value, bool):
                args.append(f"--{flag}" if value else f"--no-{flag}")
            else:
                args += [f"--{flag}", str(value)]
        with open(directory / "stdout", "wb") as out, open(directory / "stderr", "wb") as err:
            process = subprocess.Popen([sys.executable, "-m", *args], cwd=directory, env=environment(**(env or {})), stdout=out, stderr=err)
        server = Server(port, process, directory)
        try:
            _wait_for_answer(server)
            yield server
        finally:
            stop(process)


def _wait_for_answer(server: Server) -> None:
    end = time.monotonic() + 20
    while True:
        if server.process.poll() is not None:
            raise RuntimeError(f"the server ended with exit code {server.process.returncode}:\n{server.errors[-3000:]}")
        try:
            request(server.url + "/", timeout=2)
            return
        except (OSError, http.client.HTTPException):
            if time.monotonic() > end:
                raise RuntimeError(f"the server didn't answer:\n{server.errors[-3000:]}") from None
            time.sleep(0.05)


# -- HTTP -----------------------------------------------------------------------------------------


class Reply:
    def __init__(self, status: int, headers: list[tuple[str, str]], body: bytes):
        self.status, self.body = status, body
        self.header_list = [(k.lower(), v) for k, v in headers]
        self.headers = dict(self.header_list)

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def json(self) -> Any:
        return jsonlib.loads(self.body)

    def __repr__(self) -> str:
        return f"<{self.status} {self.text[:200]!r}>"


def request(url: str, method: str = "GET", *, headers: Optional[dict[str, str]] = None, json: Any = None, body: Any = None, timeout: float = 15.0) -> Reply:
    """One request on a connection of its own. Redirects aren't followed and proxies aren't used."""
    parts = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection(parts.hostname or "", parts.port, timeout=timeout)
    headers = dict(headers or {})
    if json is not None:
        body = jsonlib.dumps(json).encode()
        headers.setdefault("content-type", "application/json")
    try:
        connection.request(method, (parts.path or "/") + (f"?{parts.query}" if parts.query else ""), body=body, headers=headers)
        reply = connection.getresponse()
        return Reply(reply.status, reply.getheaders(), reply.read())
    finally:
        connection.close()


def open_stream(url: str, method: str = "GET", *, headers: Optional[dict[str, str]] = None, body: bytes = b"", timeout: float = 15.0) -> socket.socket:
    """Send a request and give the open socket, to read a stream from it or to leave."""
    parts = urllib.parse.urlsplit(url)
    sock = socket.create_connection((parts.hostname, parts.port), timeout=timeout)
    sent = {"host": parts.netloc, "content-length": str(len(body)), **(headers or {})}
    head = f"{method} {parts.path or '/'}{'?' + parts.query if parts.query else ''} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in sent.items())
    sock.sendall(head.encode() + b"\r\n" + body)
    return sock


def read_until(sock: socket.socket, text: bytes) -> bytes:
    got = b""
    while text not in got:
        data = sock.recv(65536)
        if not data:
            raise AssertionError(f"the connection ended before {text!r} came: {got[-300:]!r}")
        got += data
    return got


# -- WebSocket ------------------------------------------------------------------------------------


class WebSocketClient:
    """Just enough of RFC 6455 to talk to a server: text both ways, and close."""

    def __init__(self, url: str, *, headers: Optional[dict[str, str]] = None, timeout: float = 10.0):
        key = base64.b64encode(os.urandom(16)).decode()
        upgrade = {"upgrade": "websocket", "connection": "Upgrade", "sec-websocket-key": key, "sec-websocket-version": "13", **(headers or {})}
        self.socket = open_stream(url, headers=upgrade, timeout=timeout)
        self.left = b""
        head, _, self.left = read_until(self.socket, b"\r\n\r\n").partition(b"\r\n\r\n")
        self.status = int(head.split()[1])

    def _take(self, size: int) -> bytes:
        while len(self.left) < size:
            data = self.socket.recv(262144)
            if not data:
                raise ConnectionError("the server closed the connection")
            self.left += data
        taken, self.left = self.left[:size], self.left[size:]
        return taken

    def _send(self, kind: int, data: bytes) -> None:
        size = len(data)
        length = bytes([0x80 | size]) if size < 126 else b"\xfe" + struct.pack("!H", size) if size < 65536 else b"\xff" + struct.pack("!Q", size)
        mask = os.urandom(4)
        self.socket.sendall(bytes([0x80 | kind]) + length + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def send(self, text: str) -> None:
        self._send(1, text.encode("utf-8"))

    def receive(self) -> Any:
        """The next message as text, or the code (an int) the server closed with."""
        message = b""
        while True:
            first, second = self._take(2)
            size = second & 0x7F
            if size == 126:
                size = struct.unpack("!H", self._take(2))[0]
            elif size == 127:
                size = struct.unpack("!Q", self._take(8))[0]
            data = self._take(size)
            kind = first & 0x0F
            if kind == 8:
                return struct.unpack("!H", data[:2])[0] if data else 1005
            if kind == 9:
                self._send(10, data)
            elif kind != 10:
                message += data
                if first & 0x80:
                    return message.decode("utf-8")

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._send(8, struct.pack("!H", 1000))
        self.socket.close()

    def __enter__(self) -> WebSocketClient:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
