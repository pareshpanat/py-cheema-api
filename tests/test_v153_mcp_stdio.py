"""``cheema mcp``: whatever arrives or is printed, the stream stays good."""

import asyncio
import io
import json
import os
import pathlib
import subprocess
import sys
import textwrap

import pytest

import cheema
from cheema import Cheema, jwt_auth
from cheema.mcp.stdio import serve_stdio

ROOT = str(pathlib.Path(cheema.__file__).resolve().parents[1])
PING = '{"jsonrpc":"2.0","id":9,"method":"ping"}'


def answers(app, *lines):
    out = io.StringIO()
    assert asyncio.run(serve_stdio(app, app._mcp_servers[0], stdin=io.StringIO("\n".join(lines) + "\n"), stdout=out)) == 0
    return [json.loads(line) for line in out.getvalue().splitlines()]


MODERN = '"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28"}'


@pytest.mark.parametrize("line", [
    '{"jsonrpc":"2.0","id":[1],"method":"ping"}',
    '{"jsonrpc":"2.0","id":{"a":1},"result":{}}',
    "[" * 200_000,
    '{"jsonrpc":"2.0","id":' + "1" * 5000 + "}",
    '{"jsonrpc":"2.0","id":1,"method":"日本","params":{%s}}' % MODERN,
    '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"\\ud800",%s}}' % MODERN,
    '{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":[1]}}',
])
def test_a_bad_message_does_not_end_the_server(line):
    app = Cheema()
    app.add_mcp("/mcp")
    got = answers(app, line, PING)
    assert got[-1] == {"jsonrpc": "2.0", "id": 9, "result": {}}
    assert len(got) <= 2 and all("error" in a or "result" in a for a in got)


def test_a_refused_token_is_answered_with_the_requests_id():
    app = Cheema()
    app.add_mcp("/mcp", auth=jwt_auth(secret="s" * 32), resource_url="https://api.example.com/mcp")
    answer, = answers(app, '{"jsonrpc":"2.0","id":5,"method":"initialize","params":{}}')
    assert answer["id"] == 5 and "--token-env" in answer["error"]["message"]


def test_a_tool_that_exits_does_not_end_the_server():
    app = Cheema()
    mcp = app.add_mcp("/mcp")

    @mcp.tool()
    def leave():
        """Leave."""
        sys.exit(4)

    got = answers(app, '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"leave"}}', PING)
    assert got[0]["result"]["isError"] and got[1]["id"] == 9


@pytest.mark.parametrize("encoding", ["utf-8", "cp1252"])
def test_only_utf_8_messages_on_standard_output(tmp_path, encoding):
    (tmp_path / "noisy.py").write_text(textwrap.dedent('''
        import os, subprocess, sys
        from cheema import Cheema

        subprocess.run([sys.executable, "-c", "print('from a program')"])
        app = Cheema()
        mcp = app.add_mcp("/mcp")

        @mcp.tool()
        def echo(text: str):
            """Echo."""
            print("from print")
            os.write(1, b"from C code\\n")
            found = subprocess.run([sys.executable, "-c", "import sys; print(len(sys.stdin.read()))"], stdout=subprocess.PIPE)
            subprocess.run([sys.executable, "-c", "print('from a program')"])
            return {"text": text, "program read": int(found.stdout)}
    '''), encoding="utf-8")
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "echo", "arguments": {"text": "日本 é"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
    ]
    proc = subprocess.run(
        [sys.executable, "-m", "cheema", "mcp", "noisy:app"], cwd=tmp_path, timeout=60, capture_output=True,
        input=b"\xff not text\n" + "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines).encode("utf-8"),
        env={**os.environ, "PYTHONPATH": ROOT, "PYTHONIOENCODING": encoding},
    )
    got = [json.loads(line) for line in proc.stdout.decode("utf-8").splitlines()]
    assert got[0]["error"]["code"] == -32700
    assert got[1]["result"]["structuredContent"] == {"text": "日本 é", "program read": 0}
    assert got[2] == {"jsonrpc": "2.0", "id": 2, "result": {}}
    assert proc.stderr.count(b"from ") == 4 and proc.returncode == 0
