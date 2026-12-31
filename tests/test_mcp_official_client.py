"""The official Python MCP client against a running server.

Skipped unless the client is installed (``pip install "mcp>=2.4,<3"``); CI runs it in its own job.
"""

import asyncio
import html
import re
import socket
import sys
import textwrap
import threading
import time

import pytest

pytest.importorskip("mcp.client.oauth")
uvicorn = pytest.importorskip("uvicorn")

import httpx2  # noqa: E402
import mcp.types as types  # noqa: E402
from mcp.client import Client  # noqa: E402
from mcp.client.oauth import BrowserAuth  # noqa: E402
from mcp.client.stdio import StdioServerParameters, stdio_client  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402

from cheema import Cheema, Depends, require_scopes  # noqa: E402
from cheema.mcp import (  # noqa: E402
    Elicit,
    OAuthSignIn,
    Progress,
    mcp_elicit,
    mcp_progress,
)


@pytest.fixture(scope="module")
def served():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}/mcp"

    def check(username, password):
        return {"sub": username, "scope": "orders:read"} if password == "right" else None

    sign_in = OAuthSignIn(resource_url=url, secret="k" * 40, authenticate=check, load_user=lambda sub: {"sub": sub, "scope": "orders:read"}, scopes=["orders:read", "orders:write"])
    app = Cheema(title="orders")
    mcp = app.add_mcp("/mcp", oauth=sign_in, allow_writes=True)
    cancelled: list = []

    @mcp.expose()
    @app.get("/report")
    async def report(user=Depends(require_scopes("orders:read", user=sign_in.auth)), progress: Progress = Depends(mcp_progress)):
        """A report."""
        for i in range(3):
            await asyncio.sleep(0.02)
            progress(i + 1, 3)
        return {"for": user["sub"]}

    @mcp.expose()
    @app.delete("/orders/{order_id:int}")
    def cancel(order_id: int, ask: Elicit = Depends(mcp_elicit), user=Depends(sign_in.auth)):
        """Cancel an order."""
        if ask.confirm(f"Cancel order {order_id}?"):
            cancelled.append(order_id)
            return {"cancelled": True}
        return {"cancelled": False}

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="on"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "the server didn't start"
        time.sleep(0.02)
    yield url, cancelled
    server.should_exit = True
    thread.join(10)


def browser(password):
    """Stands in for the user's browser on the sign-in page."""

    async def open_url(url):
        async with httpx2.AsyncClient() as web:
            page = await web.get(url)
            while page.is_redirect:
                page = await web.get(page.headers["location"])
            transaction = html.unescape(re.search(r'name="transaction" value="([^"]+)"', page.text).group(1))
            done = await web.post(str(page.url), data={"transaction": transaction, "username": "ann", "password": password, "decision": "allow"})
            assert done.status_code == 303, done.text
            await web.get(done.headers["location"])

    return open_url


async def accept(context, params):
    return types.ElicitResult(action="accept", content={})


async def decline(context, params):
    return types.ElicitResult(action="decline")


@pytest.mark.parametrize("mode,version", [("auto", "2026-07-28"), ("legacy", "2025-11-25")])
def test_sign_in_call_progress_and_questions(served, mode, version):
    url, cancelled = served
    cancelled.clear()

    async def run():
        for reply, expected in ((accept, True), (decline, False), (None, None)):
            auth = BrowserAuth("test client", open_url=browser("right"))
            async with httpx2.AsyncClient(auth=auth, timeout=20) as http:
                async with Client(streamable_http_client(url, http_client=http), mode=mode, elicitation_callback=reply) as client:
                    assert client.protocol_version == version
                    assert [t.name for t in (await client.list_tools()).tools] == ["cancel", "report"]
                    seen: list = []

                    async def on_progress(progress, total, message):
                        seen.append((progress, total))

                    result = await client.call_tool("report", {}, progress_callback=on_progress)
                    assert result.structured_content == {"for": "ann"}
                    assert seen == [(1, 3), (2, 3), (3, 3)]
                    result = await client.call_tool("cancel", {"order_id": 4})
                    if expected is None:
                        assert result.is_error and "can't ask" in result.content[0].text
                    else:
                        assert result.structured_content == {"cancelled": expected}

    asyncio.run(asyncio.wait_for(run(), 60))
    assert cancelled == [4]


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_stdio(tmp_path, mode):
    (tmp_path / "local_app.py").write_text(textwrap.dedent('''
        from cheema import Cheema, Depends
        from cheema.mcp import Elicit, Progress, mcp_elicit, mcp_progress

        app = Cheema(title="local")
        mcp = app.add_mcp("/mcp", allow_writes=True)

        @mcp.expose()
        @app.post("/wipe")
        def wipe(ask: Elicit = Depends(mcp_elicit), progress: Progress = Depends(mcp_progress)):
            """Wipe."""
            wiped = ask.confirm("Wipe?")
            progress(1)  # after the question: the route runs again once it is answered
            return {"wiped": wiped}
    '''))

    async def run():
        import pathlib

        import cheema

        root = str(pathlib.Path(cheema.__file__).resolve().parents[1])
        params = StdioServerParameters(command=sys.executable, args=["-m", "cheema", "mcp", "local_app:app"], cwd=str(tmp_path), env={"PYTHONPATH": root})
        async with Client(stdio_client(params), mode=mode, elicitation_callback=accept) as client:
            seen: list = []

            async def on_progress(progress, total, message):
                seen.append(progress)

            result = await client.call_tool("wipe", {}, progress_callback=on_progress)
            assert result.structured_content == {"wiped": True}
            assert seen == [1]

    asyncio.run(asyncio.wait_for(run(), 60))
