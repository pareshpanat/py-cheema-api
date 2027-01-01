"""What an agent gets back: errors, cut replies, schemas, questions, resources and prompts."""

import asyncio
import json
import sys
import threading
import time
from enum import Enum
from typing import Literal, Optional

import pytest

from cheema import Cheema, Depends, HTTPError, Model, Response, StreamingResponse
from cheema.mcp import Elicit, Progress, mcp_elicit, mcp_progress
from cheema.mcp.components import _Template
from cheema.testing import MCPError, MCPTestClient, TestClient


def text(result):
    return result["content"][0]["text"]


def raw_rpc(app, method, params, request_id=1, **headers):
    """Sent as it is written, so text may hold half a surrogate pair."""
    body = json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}).encode("ascii")
    return TestClient(app).post("/mcp", content=body, headers={"content-type": "application/json", **headers})


# -- what a route answers ------------------------------------------------------------------

def test_a_reply_that_breaks_off_is_a_tool_error_and_is_audited():
    app = Cheema()
    mcp = app.add_mcp("/mcp")
    audit = app.use_audit()

    async def rows():
        yield b"a"
        raise RuntimeError("lost the database")

    @mcp.expose()
    @app.get("/broken")
    async def broken():
        """Breaks off."""
        return StreamingResponse(rows())

    @mcp.resource("x://broken")
    async def broken_resource():
        """Breaks off."""
        return StreamingResponse(rows())

    agent = MCPTestClient(app)
    result = agent.call_tool("broken")
    assert result["isError"] and "500" in text(result) and "database" not in text(result)
    with pytest.raises(MCPError) as failed:
        agent.read_resource("x://broken")
    assert failed.value.code == -32603
    assert [(e.action, e.outcome, e.details["status"]) for e in audit.query()] == [("mcp.resource_read", "failure", 500), ("mcp.tool_call", "failure", 500)]


def test_an_abandoned_call_is_audited():
    app = Cheema()
    mcp = app.add_mcp("/mcp", allow_writes=True)
    audit = app.use_audit()
    started = []

    @mcp.tool(read_only=False)
    async def purge():
        """Purge."""
        started.append(1)
        await asyncio.sleep(30)

    async def run():
        sent = []

        async def receive():
            return {"type": "http.request", "body": json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "purge"}}).encode(), "more_body": False}

        async def send(message):
            sent.append(message)

        task = asyncio.create_task(app({"type": "http", "method": "POST", "path": "/mcp", "query_string": b"", "headers": []}, receive, send))
        while not started:
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return sent

    assert asyncio.run(run()) == []
    event, = audit.query(action="mcp.tool_call")
    assert event.outcome == "failure" and event.details["status"] == 499


def test_a_client_that_leaves_during_progress_is_audited():
    app = Cheema()
    mcp = app.add_mcp("/mcp", allow_writes=True)
    audit = app.use_audit()
    ran = []

    @mcp.tool(read_only=False)
    async def purge(progress: Progress = Depends(mcp_progress)):
        """Purge."""
        ran.append(1)
        progress(1, 2)
        await asyncio.sleep(30)

    version = "2026-07-28"
    params = {"name": "purge", "arguments": {}, "_meta": {"progressToken": "t", "io.modelcontextprotocol/protocolVersion": version}}
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}).encode()
    headers = {"accept": "application/json, text/event-stream", "mcp-protocol-version": version, "mcp-method": "tools/call", "mcp-name": "purge"}

    async def run():
        left = asyncio.Event()
        messages = [{"type": "http.request", "body": body, "more_body": False}]

        async def receive():
            if messages:
                return messages.pop()
            await left.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if b"progress" in message.get("body", b""):
                left.set()

        scope = {"type": "http", "method": "POST", "path": "/mcp", "query_string": b"", "headers": [(k.encode(), v.encode()) for k, v in headers.items()]}
        await asyncio.wait_for(app(scope, receive, send), 5)

    asyncio.run(run())
    event, = audit.query(action="mcp.tool_call")
    assert ran == [1] and (event.target, event.outcome, event.details["status"]) == ("purge", "failure", 499)


def test_a_redirect_is_not_a_success():
    app = Cheema()
    mcp = app.add_mcp("/mcp")
    audit = app.use_audit()

    @mcp.expose()
    @mcp.expose_resource()
    @app.get("/inbox")
    async def inbox():
        """Inbox."""
        return Response(status=303, headers=[(b"location", b"/login")])

    agent = MCPTestClient(app)
    result = agent.call_tool("inbox")
    assert result["isError"] and "/login" in text(result)
    with pytest.raises(MCPError, match="/login"):
        agent.read_resource("py-cheema-api://inbox")
    assert {e.outcome for e in audit.query()} == {"failure"}


def test_the_size_of_a_binary_reply_is_its_own():
    app = Cheema()
    mcp = app.add_mcp("/mcp", max_result=1024)

    @mcp.expose()
    @app.get("/logo")
    async def logo():
        """Logo."""
        return Response(headers=[(b"content-type", b"image/png")], body=b"x" * 5000)

    assert "5000 bytes of image/png" in text(MCPTestClient(app).call_tool("logo"))


class Size(Enum):
    S = "s"
    M = "m"


class Item(Model):
    id: int
    secret: str = ""
    size: Optional[Literal["s", "m"]] = None
    kind: Optional[Size] = None


class Odd(Model):
    nullable: int
    properties: str


def test_output_schemas_accept_what_the_routes_send():
    app = Cheema()
    mcp = app.add_mcp("/mcp", max_result=1024)

    @mcp.expose()
    @app.get("/item", response_model=Item)
    async def item(n: int = 1):
        """An item."""
        return {"id": n, "secret": "x" * n}

    @mcp.expose()
    @app.get("/public", response_model=Item, response_model_exclude={"id"})
    async def public():
        """Without the id."""
        return {"id": 1}

    @mcp.expose()
    @app.get("/short", response_model=Item, response_model_include={"secret"})
    async def short():
        """One field."""
        return {"id": 1}

    @mcp.expose()
    @app.get("/odd", response_model=Odd)
    async def odd():
        """Odd names."""
        return {"nullable": 1, "properties": "p"}

    @mcp.expose()
    @app.head("/head", response_model=Item)
    async def head():
        """Headers only."""
        return {"id": 1}

    agent = MCPTestClient(app)
    tools = {t["name"]: t for t in agent.list_tools()}
    schema = tools["item"]["outputSchema"]
    assert schema["required"] == ["id"]
    for field in ("size", "kind"):
        prop = schema["properties"][field]
        options = [schema["$defs"][o["$ref"].rsplit("/", 1)[1]] if "$ref" in o else o for o in prop.get("anyOf", [prop])]
        assert any(None in o.get("enum", ()) or o.get("type") == "null" for o in options), prop
    assert "required" not in tools["public"]["outputSchema"] and "required" not in tools["short"]["outputSchema"]
    assert set(tools["odd"]["outputSchema"]["properties"]) == {"nullable", "properties"}
    assert sorted(tools["odd"]["outputSchema"]["required"]) == ["nullable", "properties"]
    assert "outputSchema" not in tools["head"]
    assert agent.call_tool("item")["structuredContent"]["size"] is None
    # cut, it can't hold what the schema promises, and clients only pass on an error then
    cut = agent.call_tool("item", {"n": 3000})
    assert cut["isError"] and "Cut at 1024 bytes" in text(cut) and "structuredContent" not in cut


def test_a_long_reply_without_a_schema_is_still_a_success():
    app = Cheema()
    mcp = app.add_mcp("/mcp", max_result=1024)

    @mcp.tool()
    async def log():
        """A long log."""
        return "x" * 3000

    result = MCPTestClient(app).call_tool("log")
    assert result["isError"] is False and "Cut at 1024 bytes" in text(result)


def test_half_a_surrogate_pair_gets_a_json_rpc_answer():
    app = Cheema()
    mcp = app.add_mcp("/mcp")
    ran = []

    @mcp.expose()
    @app.get("/echo")
    async def echo(a: str = ""):
        """Echo."""
        ran.append(a)
        return {"a": a}

    @mcp.prompt()
    async def say(what: str):
        """Say."""
        return what

    broken = "\ud800"
    answer = raw_rpc(app, "tools/call", {"name": "echo", "arguments": {"a": broken}})
    assert answer.json()["result"]["isError"] and ran == []
    assert raw_rpc(app, "tools/call", {"name": broken}).json()["error"]["code"] == -32602
    assert raw_rpc(app, "resources/read", {"uri": broken}).json()["error"]["code"] in (-32601, -32602)
    assert raw_rpc(app, "prompts/get", {"name": "say", "arguments": {"what": broken}}).json()["result"]["messages"][0]["content"]["text"] == "?"
    refused = raw_rpc(app, "tools/call", {"name": "echo"}, request_id=broken)
    assert refused.status_code == 400 and refused.json()["error"]["code"] == -32600 and ran == []
    assert raw_rpc(app, "tools/call", {"name": "echo", "arguments": {"a": "\U0001f600"}}).json()["result"]["structuredContent"] == {"a": "\U0001f600"}


# -- tools that end in their own way ---------------------------------------------------------

class Odd1(BaseException):
    pass


@pytest.mark.parametrize("progress", [None, [].append])
@pytest.mark.parametrize("how", ["exit", "base", "cancelled"])
def test_a_tool_cannot_stop_the_server(how, progress):
    app = Cheema()
    mcp = app.add_mcp("/mcp")
    audit = app.use_audit()

    @mcp.tool()
    async def bad(report: Progress = Depends(mcp_progress)):
        """Bad."""
        if how == "exit":
            sys.exit(3)
        if how == "base":
            raise Odd1()
        task = asyncio.ensure_future(asyncio.sleep(5))
        task.cancel()
        await task

    with MCPTestClient(app) as agent:
        result = agent.call_tool("bad", progress=progress)
        assert result["isError"] and "500" in text(result)
        assert agent.tool_names() == ["bad"]  # still there
    assert audit.query(action="mcp.tool_call")[0].details["status"] == 500


@pytest.mark.parametrize("code,expected", [(3, {"exit_code": 3}), (None, {"exit_code": 0}), ("no such table", {"exit_code": 1, "error": "no such table"})])
def test_sys_exit_is_a_commands_exit_code(code, expected):
    app = Cheema()

    @app.command()
    def reindex():
        """Reindex."""
        sys.exit(code)

    mcp = app.add_mcp("/mcp", allow_writes=True)
    mcp.add_commands(["reindex"])
    result = MCPTestClient(app).call_tool("reindex")
    assert result["isError"] is bool(code)
    assert json.loads(text(result).removeprefix("HTTP 500: ")) == {"command": "reindex", **expected}


def test_yes_or_no_arguments_of_commands():
    app = Cheema()

    @app.command()
    def clean(wipe=False, deep: bool = False):
        """Clean."""
        return {"wipe": wipe, "deep": deep}

    app.add_mcp("/mcp", allow_writes=True).add_commands(["clean"])
    agent = MCPTestClient(app)
    for given, expected in ((True, True), ("false", False), ("yes", True)):
        assert agent.call_tool("clean", {"wipe": given, "deep": given})["structuredContent"]["result"] == {"wipe": expected, "deep": expected}
    for name in ("wipe", "deep"):
        result = agent.call_tool("clean", {name: "maybe"})
        assert "HTTP 400" in text(result) and "true or false" in text(result)


# -- scheduled jobs ---------------------------------------------------------------------------

def jobs_app(**options):
    from cheema.scheduler import Scheduler

    app = Cheema(request_timeout=0.1)
    ran = []
    for name in ("public", "private"):
        scheduler = Scheduler(name=name)
        app.add_scheduler(scheduler, run=False)

        async def job(name=name):
            await asyncio.sleep(0.3)
            ran.append(name)

        scheduler.every(hours=1, name=f"{name}_job")(job)
    mcp = app.add_mcp("/mcp", allow_writes=True, **options)
    return app, mcp, ran


def test_add_jobs_for_one_scheduler_runs_no_other():
    app, mcp, ran = jobs_app()
    mcp.add_jobs(scheduler="public", allow_run=True)
    agent = MCPTestClient(app)
    result = agent.call_tool("run_scheduled_job", {"job": "private_job", "scheduler_name": "private"})
    assert "HTTP 404" in text(result) and "public" in text(result) and ran == []
    assert "private_job" not in text(agent.call_tool("run_scheduled_job", {"job": "private_job"})).split("named")[0]
    assert list(agent.call_tool("list_scheduled_jobs")["structuredContent"]) == ["public"]
    for extra in ({}, {"scheduler_name": "public"}):
        assert agent.call_tool("run_scheduled_job", {"job": "public_job", **extra})["structuredContent"]["status"] == "succeeded"
    assert ran == ["public", "public"]


def test_a_job_goes_on_after_the_call_stops_waiting():
    app, mcp, ran = jobs_app(timeout=0.2)
    mcp.add_jobs(allow_run=True)
    with MCPTestClient(app) as agent:
        result = agent.call_tool("run_scheduled_job", {"job": "public_job"})
        assert result["structuredContent"]["status"] == "running" and ran == []
        agent.client._run(asyncio.sleep(0.3))
        assert ran == ["public"]


# -- questions ----------------------------------------------------------------------------------

def test_an_answer_carried_in_request_state_runs_the_action_once():
    app = Cheema()
    mcp = app.add_mcp("/mcp", allow_writes=True)
    rows, ran = [500], []

    @mcp.tool(read_only=False)
    async def purge(ask: Elicit = Depends(mcp_elicit)):
        """Purge."""
        if not ask.confirm("Purge?") or (rows[0] > 100 and not ask.confirm("More than 100, really?")):
            return {}
        ran.append(rows[0])
        return {"n": len(ran)}

    agent = MCPTestClient(app)
    base = {"name": "purge", "arguments": {}, "_meta": {"io.modelcontextprotocol/clientCapabilities": {"elicitation": {}}}}
    state = agent.request("tools/call", base)["requestState"]
    state = agent.request("tools/call", {**base, "requestState": state, "inputResponses": {"q1": {"action": "accept"}}})["requestState"]
    rows[0] = 50  # the second question isn't asked any more
    assert agent.request("tools/call", {**base, "requestState": state})["structuredContent"] == {"n": 1}
    for _ in range(2):
        with pytest.raises(MCPError, match="already used"):
            agent.request("tools/call", {**base, "requestState": state})
    assert ran == [50]


def test_a_question_asked_while_the_reply_is_sent():
    app = Cheema()
    mcp = app.add_mcp("/mcp")
    done = []

    @mcp.expose()
    @app.get("/rows")
    async def rows(ask: Elicit = Depends(mcp_elicit)):
        """Rows."""
        async def body():
            yield b"a"
            if ask.confirm("More?"):
                done.append(1)
                yield b"b"

        return StreamingResponse(body(), media_type="text/plain")

    agent = MCPTestClient(app)
    refused = agent.call_tool("rows")
    assert refused["isError"] and "can't ask" in text(refused) and done == []
    assert text(agent.call_tool("rows", answer=lambda question: True)) == "ab" and done == [1]


# -- resources and prompts -----------------------------------------------------------------------

def test_plain_functions_dont_hold_up_the_server():
    app = Cheema()
    mcp = app.add_mcp("/mcp", timeout=0.3)
    threads = []

    @mcp.resource("x://quick")
    def quick():
        """Quick."""
        threads.append(threading.current_thread())
        for i in range(3):
            threads.append(threading.current_thread())
            yield {"n": i}

    @mcp.resource("x://slow")
    def slow():
        """Slow."""
        time.sleep(0.45)

    @mcp.prompt()
    def start():
        """Start."""
        threads.append(threading.current_thread())
        return "go"

    @mcp.prompt()
    def stuck():
        """Stuck."""
        time.sleep(0.45)

    agent = MCPTestClient(app)
    assert agent.read_resource("x://quick")[0]["text"] == '[{"n":0},{"n":1},{"n":2}]'
    assert agent.get_prompt("start")["messages"][0]["content"]["text"] == "go"
    assert threads and threading.main_thread() not in threads
    for call in (lambda: agent.read_resource("x://slow"), lambda: agent.get_prompt("stuck")):
        with pytest.raises(MCPError, match="longer than 0.3 seconds"):
            call()


def test_a_cursor_is_read_in_the_thread_that_made_it():
    import sqlite3

    app = Cheema()
    mcp = app.add_mcp("/mcp")

    @mcp.resource("db://rows", max_rows=2)
    def rows():
        """Rows."""
        return sqlite3.connect(":memory:").execute("SELECT 1 AS n UNION SELECT 2 UNION SELECT 3")

    content, = MCPTestClient(app).read_resource("db://rows")
    assert content["text"] == '[{"n":1},{"n":2}]' and content["_meta"] == {"cheema/rowLimit": 2}


class Money:
    def __init__(self, amount):
        self.amount = amount


def test_resources_keep_their_declared_type_and_the_apps_encoders():
    app = Cheema()
    mcp = app.add_mcp("/mcp")
    app.json_encoder(Money, lambda m: f"${m.amount}")

    @mcp.resource("x://readme", mime_type="text/markdown")
    def readme():
        """Readme."""
        return "# Héllo"

    @mcp.resource("x://logo", mime_type="image/png")
    async def logo():
        """Logo."""
        return b"png"

    @mcp.resource("x://plain")
    async def plain():
        """No type given."""
        return "text"

    @mcp.resource("x://prices")
    def prices():
        """Prices."""
        return [{"price": Money(5)}]

    @mcp.resource("x://prices.csv", mime_type="text/csv")
    def prices_csv():
        """Prices."""
        return [{"price": Money(5)}]

    agent = MCPTestClient(app)
    got = {uri: agent.read_resource(uri)[0] for uri in ("x://readme", "x://logo", "x://plain", "x://prices", "x://prices.csv")}
    assert (got["x://readme"]["mimeType"], got["x://readme"]["text"]) == ("text/markdown", "# Héllo")
    assert (got["x://logo"]["mimeType"], got["x://logo"]["blob"]) == ("image/png", "cG5n")
    assert got["x://plain"]["mimeType"] == "text/plain"
    assert got["x://prices"]["text"] == '[{"price":"$5"}]'
    assert "$5" in got["x://prices.csv"]["text"]


def test_variables_in_a_uri_are_decoded():
    app = Cheema(title="shop")
    mcp = app.add_mcp("/mcp")

    @mcp.resource("notes://{name}/text")
    async def note(name: str):
        """Note."""
        return {"name": name}

    @mcp.expose_resource()
    @app.get("/people/{who}")
    async def person(who: str):
        return {"who": who}

    agent = MCPTestClient(app)
    assert agent.read_resource("notes://New%20York%C3%A9/text")[0]["text"] == '{"name":"New Yorké"}'
    # a function never got a "/" in a variable, so one that opens files stays inside its folder
    assert agent.read_resource("notes://..%2Fetc/text")[0]["text"] == '{"name":"..%2Fetc"}'
    assert agent.read_resource("shop://people/New%20York")[0]["text"] == '{"who":"New York"}'
    for uri in ("shop://people/a%2Fb", "notes://x" + "y" * 9000 + "/text"):
        with pytest.raises(MCPError) as refused:
            agent.read_resource(uri)
        assert refused.value.code == -32602


def test_matching_a_uri_takes_time_in_line_with_its_length():
    template = _Template("files://{name}.{part}.{ext}")
    assert template.match("files://a.b.c.d") == {"name": "a.b", "part": "c", "ext": "d"}
    assert template.match("files://a.b") is None and template.match("files://a.b.c/d") is None
    started = time.perf_counter()
    assert template.match("files://" + "." * 200_000 + "/") is None
    assert template.match("files://" + "a." * 100_000 + "?") is None
    assert time.perf_counter() - started < 0.5


def test_a_prompt_that_fails_answers_in_json_rpc():
    app = Cheema()
    mcp = app.add_mcp("/mcp")

    @mcp.prompt()
    async def broken():
        """Broken."""
        raise RuntimeError("no database")

    @mcp.prompt()
    def refuses():
        """Refuses."""
        raise ValueError("pick another")

    @mcp.prompt()
    def shout(name: str, times: int = 1):
        """Shout."""
        return name.upper() * times

    agent = MCPTestClient(app)
    with pytest.raises(MCPError) as failed:
        agent.get_prompt("broken")
    assert failed.value.code == -32603 and "database" not in failed.value.message
    with pytest.raises(MCPError, match="pick another"):
        agent.get_prompt("refuses")
    assert agent.get_prompt("shout", {"name": 5, "times": 2})["messages"][0]["content"]["text"] == "55"


def test_an_http_error_from_a_route_reads_as_before():
    app = Cheema()
    mcp = app.add_mcp("/mcp")

    @mcp.expose()
    @app.get("/teapot")
    async def teapot():
        """Teapot."""
        raise HTTPError(418, "teapot")

    assert text(MCPTestClient(app).call_tool("teapot")) == 'HTTP 418: {"error":"teapot","detail":null}'


def test_passwords_in_a_list_are_masked_in_the_audit_event():
    class User(Model):
        name: str
        password: str

    class Users(Model):
        users: list[User]

    app = Cheema()
    mcp = app.add_mcp("/mcp", allow_writes=True)
    audit = app.use_audit()

    @mcp.expose()
    @app.post("/users")
    async def add_users(body: Users):
        """Add users."""
        return {"added": len(body.users)}

    result = MCPTestClient(app).call_tool("add_users", {"body": {"users": [{"name": "ann", "password": "hunter22"}]}})
    assert result["structuredContent"] == {"added": 1}
    event, = audit.query(action="mcp.tool_call")
    assert "ann" in str(event.details) and "hunter22" not in str(event.details)


def test_a_list_of_messages_is_refused_whatever_the_version():
    app = Cheema()
    app.add_mcp("/mcp")
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    for version in ("2025-03-26", "2025-06-18", "2025-11-25"):
        reply = TestClient(app).post("/mcp", json=[ping, ping], headers={"mcp-protocol-version": version})
        assert reply.status_code == 400 and reply.json()["error"]["code"] == -32600, version
