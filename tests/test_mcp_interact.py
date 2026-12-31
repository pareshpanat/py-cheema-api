"""Progress and questions on MCP tool calls."""

import asyncio
import json
import time

import pytest

from cheema import APIRouter, Cheema, Depends, GZipMiddleware, Model, jwt_auth
from cheema.mcp import Elicit, Progress, mcp_elicit, mcp_progress
from cheema.mcp.interact import form_schema, open_state, seal_state
from cheema.mcp.stdio import handle_line
from cheema.testing import MCPError, MCPTestClient, TestClient

V = "2026-07-28"
CAPS = {"io.modelcontextprotocol/clientCapabilities": {"elicitation": {}}}
ACCEPT = "application/json, text/event-stream"
SESSION = "cheema-elicit-abc"


class Reason(Model):
    reason: str
    count: int = 1


def make_app(**options):
    app = Cheema(title="orders")
    mcp = app.add_mcp("/mcp", allow_writes=True, **options)
    done: list = []
    stopped: list = []

    @mcp.expose()
    @app.get("/report")
    async def report(steps: int = 3, pause: float = 0.0, progress: Progress = Depends(mcp_progress)):
        """A report."""
        try:
            for i in range(steps):
                await asyncio.sleep(pause)
                progress(i + 1, steps, f"part {i + 1}")
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            stopped.append("report")
            raise
        done.append("report")
        return {"rows": steps}

    @mcp.expose()
    @app.get("/blocking")
    def blocking(progress: Progress = Depends(mcp_progress)):
        """A blocking job."""
        for value in (1, 1, 0.5, 2):
            progress(value)
        return {"enabled": progress.enabled}

    @mcp.expose()
    @app.delete("/orders/{order_id:int}")
    def cancel(order_id: int, ask: Elicit = Depends(mcp_elicit)):
        """Cancel an order."""
        try:
            if not ask.confirm(f"Cancel order {order_id}?"):
                return {"cancelled": False}
        except Exception:  # must not be able to swallow a question
            pass
        done.append(order_id)
        return {"cancelled": True}

    @mcp.expose()
    @app.post("/refund")
    async def refund(ask: Elicit = Depends(mcp_elicit)):
        """Refund."""
        if not ask.confirm("Refund?"):
            return {"refunded": False}
        why = ask.form("Why?", Reason)
        if why is None:
            return {"refunded": False}
        done.append("refund")
        return {"refunded": True, "reason": why.reason, "count": why.count}

    return app, mcp, done, stopped


def yes(question):
    return True if not question["requestedSchema"]["properties"] else {"reason": "broken"}


def message(method, params, request_id=1):
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}


def modern(name, arguments=None, meta=None, request_id=1, **extra):
    meta = {"io.modelcontextprotocol/protocolVersion": V, **(meta or {})}
    body = message("tools/call", {"name": name, "arguments": arguments or {}, "_meta": meta, **extra}, request_id)
    headers = {"accept": ACCEPT, "mcp-protocol-version": V, "mcp-method": "tools/call", "mcp-name": name}
    return body, headers


def legacy(name, arguments=None, meta=None, request_id=1, session=SESSION):
    params = {"name": name, "arguments": arguments or {}}
    if meta:
        params["_meta"] = meta
    headers = {"accept": ACCEPT, "mcp-protocol-version": "2025-11-25"}
    if session:
        headers["mcp-session-id"] = session
    return message("tools/call", params, request_id), headers


class Call:
    """One POST to the app over ASGI that can be read event by event and abandoned."""

    def __init__(self, app, body, headers):
        self.status = None
        self.headers = {}
        self.chunks: asyncio.Queue = asyncio.Queue()
        self.leave = asyncio.Event()
        raw = json.dumps(body).encode()
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "query_string": b"",
            "headers": [(k.encode(), v.encode()) for k, v in {"content-type": "application/json", **headers}.items()],
        }
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": raw, "more_body": False}
            await self.leave.wait()
            return {"type": "http.disconnect"}

        async def send(msg):
            if msg["type"] == "http.response.start":
                self.status = msg["status"]
                self.headers = {k.decode().lower(): v.decode() for k, v in msg["headers"]}
            elif msg["type"] == "http.response.body":
                await self.chunks.put(msg.get("body", b""))
                if not msg.get("more_body"):
                    await self.chunks.put(None)
                elif msg.get("body"):
                    await self.on_send()

        self.task = asyncio.ensure_future(app(scope, receive, send))

    async def on_send(self):
        """Called while a piece of a streamed reply is being sent."""

    async def chunk(self):
        return await asyncio.wait_for(self.chunks.get(), 5)

    async def event(self):
        while True:
            chunk = await self.chunk()
            if chunk is None:
                return None
            if chunk.startswith(b"event: message"):
                return json.loads(chunk.split(b"data: ", 1)[1])

    async def json(self):
        out = b""
        while (chunk := await self.chunk()) is not None:
            out += chunk
        await self.task
        return json.loads(out)


async def answer(app, request_id, result, headers=None):
    call = Call(app, {"jsonrpc": "2.0", "id": request_id, "result": result}, headers or {"mcp-session-id": SESSION})
    out = b""
    while (chunk := await call.chunk()) is not None:
        out += chunk
    await call.task
    return call.status, out


def nothing_left(app, mcp):
    assert app._inflight_http == 0
    assert mcp._waiting == {} and mcp._asking == 0


# -- progress ----------------------------------------------------------------------------

def test_progress_is_streamed_as_the_tool_reports_it():
    app, mcp, done, _ = make_app()
    seen: list = []
    with MCPTestClient(app) as client:
        result = client.call_tool("report", progress=seen.append)
    assert result["structuredContent"] == {"rows": 3}
    assert [(p["progress"], p["total"], p["message"]) for p in seen] == [(1, 3, "part 1"), (2, 3, "part 2"), (3, 3, "part 3")]
    assert len({p["progressToken"] for p in seen}) == 1
    nothing_left(app, mcp)


@pytest.mark.parametrize("make", [modern, legacy])
def test_stream_format_for_both_protocols(make):
    app, mcp, _, _ = make_app()

    async def run():
        meta = {"progressToken": "t1"}
        body, headers = make("report", {"steps": 2}, meta, request_id=7)
        call = Call(app, body, headers)
        first, second, final = await call.event(), await call.event(), await call.event()
        assert call.status == 200 and call.headers["content-type"].startswith("text/event-stream")
        assert call.headers["x-accel-buffering"] == "no"
        assert first == {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progressToken": "t1", "progress": 1, "total": 2, "message": "part 1"}}
        assert second["params"]["progress"] == 2
        assert final["id"] == 7 and final["result"]["structuredContent"] == {"rows": 2}
        await call.task

    asyncio.run(run())
    nothing_left(app, mcp)


def test_reply_stays_plain_json_unless_something_is_streamed():
    app, _, _, _ = make_app()

    async def run():
        cases = (
            ("report", None, {}),  # no progress token
            ("report", {"progressToken": 1}, {"accept": "application/json"}),  # can't take a stream
            ("cancel", {"progressToken": 1}, {}),  # a token, but the tool reports nothing
        )
        for name, meta, change in cases:
            body, headers = modern(name, {"order_id": 1} if name == "cancel" else None, {**CAPS, **(meta or {})} if name == "report" else meta)
            call = Call(app, body, {**headers, **change})
            await call.json()
            assert call.headers["content-type"].startswith("application/json")

    asyncio.run(run())


def test_progress_values_only_grow_and_work_from_a_thread():
    app, _, _, _ = make_app()
    seen: list = []
    with MCPTestClient(app) as client:
        result = client.call_tool("blocking", progress=seen.append)
        assert [p["progress"] for p in seen] == [1, 2]
        assert result["structuredContent"] == {"enabled": True}
        assert client.call_tool("blocking")["structuredContent"] == {"enabled": False}
    assert TestClient(app).get("/blocking").json() == {"enabled": False}


def test_route_auth_still_answers_with_a_challenge_when_a_token_was_sent():
    from tests.test_mcp_auth import RESOURCE, bearer, make_token

    app = Cheema()
    auth = jwt_auth(secret="s" * 32)
    mcp = app.add_mcp("/mcp", auth=auth, resource_url=RESOURCE)

    from cheema import require_scopes

    @mcp.expose()
    @app.get("/secret")
    async def secret(user=Depends(require_scopes("x", user=auth)), progress: Progress = Depends(mcp_progress)):
        """Secret."""
        progress(1)
        return {}

    body, headers = modern("secret", meta={"progressToken": 1})
    resp = TestClient(app).post("/mcp", json=body, headers={**headers, **bearer(make_token(aud=RESOURCE))})
    assert resp.status_code == 403
    assert 'error="insufficient_scope"' in resp.headers["www-authenticate"]


@pytest.mark.parametrize("make,cancels", [(modern, True), (legacy, False)])
def test_closing_the_stream_stops_the_tool_on_the_new_protocol_only(make, cancels):
    app, mcp, done, stopped = make_app()

    async def run():
        body, headers = make("report", {"steps": 5, "pause": 0.05}, {"progressToken": 1})
        call = Call(app, body, headers)
        await call.event()
        call.leave.set()
        await asyncio.wait_for(call.task, 5)
        await asyncio.sleep(0.05)

    asyncio.run(run())
    assert (stopped, done) == ((["report"], []) if cancels else ([], ["report"]))
    nothing_left(app, mcp)


def test_quiet_stretches_get_keepalive_comments(monkeypatch):
    monkeypatch.setattr("cheema.mcp.server._KEEPALIVE_SECONDS", 0.02)
    app, _, _, _ = make_app()

    async def run():
        body, headers = modern("report", {"steps": 2, "pause": 0.1}, {"progressToken": 1})
        call = Call(app, body, headers)
        chunks = []
        while (chunk := await call.chunk()) is not None:
            chunks.append(chunk)
        assert b": ping\n\n" in chunks

    asyncio.run(run())


def test_compression_does_not_hold_back_events():
    app, _, done, _ = make_app()
    app.use_asgi(GZipMiddleware(minimum_size=1))

    async def run():
        body, headers = modern("report", {"steps": 2, "pause": 0.1}, {"progressToken": 1})
        call = Call(app, body, {**headers, "accept-encoding": "gzip"})
        assert (await call.event())["params"]["progress"] == 1
        assert done == []  # it arrived while the tool was still running
        assert "content-encoding" not in call.headers
        while await call.chunk() is not None:
            pass

    asyncio.run(run())


def test_a_tool_that_runs_too_long_ends_the_stream_with_an_error():
    app, mcp, _, _ = make_app(timeout=0.15)
    seen: list = []
    with MCPTestClient(app) as client:
        result = client.call_tool("report", {"steps": 100, "pause": 0.05}, progress=seen.append)
    assert result["isError"] and "longer than" in result["content"][0]["text"]
    assert seen
    nothing_left(app, mcp)


# -- questions ---------------------------------------------------------------------------

def test_confirm_accept_decline_and_close():
    app, mcp, done, _ = make_app()
    with MCPTestClient(app) as client:
        for reply, cancelled in ((False, False), (None, False), (True, True)):
            result = client.call_tool("cancel", {"order_id": 5}, answer=lambda q: reply)
            assert result["structuredContent"] == {"cancelled": cancelled}
    assert done == [5]
    nothing_left(app, mcp)


def test_a_client_that_cannot_ask_gets_an_error_and_nothing_happens():
    app, mcp, done, _ = make_app()
    with MCPTestClient(app) as client:
        result = client.call_tool("cancel", {"order_id": 5})
    assert result["isError"] and "can't ask" in result["content"][0]["text"]
    assert done == []
    for body, headers in (legacy("cancel", {"order_id": 5}, session=None), modern("cancel", {"order_id": 5}, {"io.modelcontextprotocol/clientCapabilities": {"elicitation": {"url": {}}}})):
        resp = TestClient(app).post("/mcp", json=body, headers=headers).json()
        assert resp["result"]["isError"] is True
    assert done == []
    nothing_left(app, mcp)


def test_plain_http_is_not_asked():
    app, _, done, _ = make_app()
    assert TestClient(app).delete("/orders/9").json() == {"cancelled": True}
    assert done == [9]
    assert TestClient(app).post("/refund").json() == {"refunded": False}  # form() gives nothing over HTTP


def test_several_questions_and_a_form():
    app, mcp, done, _ = make_app()
    asked: list = []

    def reply(question):
        asked.append(question)
        return yes(question)

    with MCPTestClient(app) as client:
        result = client.call_tool("refund", answer=reply)
    assert result["structuredContent"] == {"refunded": True, "reason": "broken", "count": 1}
    assert [q["message"] for q in asked] == ["Refund?", "Why?"]
    assert asked[1]["requestedSchema"] == {"type": "object", "properties": {"reason": {"type": "string"}, "count": {"type": "integer"}}, "required": ["reason"]}
    assert done == ["refund"]


def test_an_answer_that_does_not_fit_the_form_runs_nothing():
    app, _, done, _ = make_app()
    with MCPTestClient(app) as client:
        result = client.call_tool("refund", answer=lambda q: True if not q["requestedSchema"]["properties"] else {"count": "many"})
    assert result["isError"] and "didn't match the form" in result["content"][0]["text"]
    assert done == []


def _ask_once(client, app, arguments, headers_extra=None):
    body, headers = modern("cancel", arguments, CAPS)
    return client.post("/mcp", json=body, headers={**headers, **(headers_extra or {})}).json()["result"]


def _reply(client, state, arguments, headers_extra=None, responses=None):
    body, headers = modern("cancel", arguments, CAPS, request_id=2, requestState=state, inputResponses=responses if responses is not None else {"q1": {"action": "accept", "content": {}}})
    return client.post("/mcp", json=body, headers={**headers, **(headers_extra or {})}).json()


def test_request_state_is_bound_to_the_call_the_user_and_time():
    app, mcp, done, _ = make_app(elicitation_timeout=60)
    client = TestClient(app)
    ann = {"authorization": "Bearer ann"}
    first = _ask_once(client, app, {"order_id": 1}, ann)
    assert first["resultType"] == "input_required"
    assert list(first["inputRequests"]) == ["q1"]
    state = first["requestState"]
    flipped = state[:-2] + ("A" if state[-2] != "A" else "B") + state[-1]
    for bad in (
        _reply(client, flipped, {"order_id": 1}, ann),
        _reply(client, "junk", {"order_id": 1}, ann),
        _reply(client, state, {"order_id": 2}, ann),  # other arguments
        _reply(client, state, {"order_id": 1}, {"authorization": "Bearer bob"}),  # other caller
    ):
        assert bad["error"]["code"] == -32602
    assert done == []
    assert _reply(client, state, {"order_id": 1}, ann)["result"]["structuredContent"] == {"cancelled": True}
    again = _reply(client, state, {"order_id": 1}, ann)
    assert "already used" in again["error"]["message"]
    assert done == [1]


def test_request_state_expires_and_needs_the_same_key():
    key = b"k" * 32
    sealed = seal_state(key, {"t": "x"}, ttl=10, now=1000)
    assert open_state(key, sealed, now=1005)["t"] == "x"
    assert open_state(key, sealed, now=1011) is None
    assert open_state(b"j" * 32, sealed, now=1005) is None


def test_state_secret_lets_another_worker_take_the_answer():
    first, _, _, _ = make_app(state_secret="shared-secret-" * 3)
    second, _, done, _ = make_app(state_secret="shared-secret-" * 3)
    asked = _ask_once(TestClient(first), first, {"order_id": 3})
    assert _reply(TestClient(second), asked["requestState"], {"order_id": 3})["result"]["structuredContent"] == {"cancelled": True}
    assert done == [3]


def test_an_answer_counts_only_for_the_question_that_was_put():
    app = Cheema()
    mcp = app.add_mcp("/mcp", allow_writes=True)
    rows = {"n": 3}
    done: list = []

    @mcp.expose()
    @app.delete("/old")
    def purge(ask: Elicit = Depends(mcp_elicit)):
        """Delete old rows."""
        if ask.confirm(f"Delete {rows['n']} rows?"):
            done.append(rows["n"])
        return {}

    client = TestClient(app)
    body, headers = modern("purge", meta=CAPS)
    first = client.post("/mcp", json=body, headers=headers).json()["result"]
    rows["n"] = 300
    body, headers = modern("purge", meta=CAPS, requestState=first["requestState"], inputResponses={"q1": {"action": "accept"}})
    again = client.post("/mcp", json=body, headers=headers).json()["result"]
    assert again["resultType"] == "input_required"
    assert again["inputRequests"]["q1"]["params"]["message"] == "Delete 300 rows?"
    assert done == []


def test_an_answer_sent_without_being_asked_is_ignored():
    app, _, done, _ = make_app()
    body, headers = modern("cancel", {"order_id": 1}, CAPS, inputResponses={"q1": {"action": "accept"}})
    result = TestClient(app).post("/mcp", json=body, headers=headers).json()["result"]
    assert result["resultType"] == "input_required" and done == []


def test_too_many_questions():
    app = Cheema()
    mcp = app.add_mcp("/mcp")

    @mcp.expose()
    @app.get("/nag")
    def nag(ask: Elicit = Depends(mcp_elicit)):
        """Nag."""
        for i in range(50):
            ask.confirm(f"Really {i}?")
        return {}

    with MCPTestClient(app) as client:
        result = client.call_tool("nag", answer=lambda q: True)
    assert result["isError"] and "more than 10 questions" in result["content"][0]["text"]


def test_a_resource_read_cannot_ask():
    app = Cheema()
    mcp = app.add_mcp("/mcp")

    @mcp.expose_resource()
    @app.get("/thing")
    def thing(ask: Elicit = Depends(mcp_elicit)):
        """A thing."""
        ask.confirm("Sure?")
        return {}

    with MCPTestClient(app) as client, pytest.raises(MCPError, match="needs an answer"):
        client.read_resource("py-cheema-api://thing")


def test_questions_work_in_tools_routers_and_task_groups_and_clean_up_dependencies():
    app = Cheema(dependency_cleanup=True)
    mcp = app.add_mcp("/mcp", allow_writes=True)
    log: list = []

    def transaction():
        try:
            yield "tx"
            log.append("commit")
        except BaseException:
            log.append("rollback")
            raise

    @mcp.tool(read_only=False)
    async def wipe(ask: Elicit = Depends(mcp_elicit), tx=Depends(transaction)) -> str:
        """Wipe."""
        async def one():
            return ask.confirm("Wipe?")

        async with asyncio.TaskGroup() as group:
            task = group.create_task(one())
        return "wiped" if task.result() else "kept"

    router = APIRouter()

    @router.get("/r")
    def routed(ask: Elicit = Depends(mcp_elicit)):
        """Routed."""
        return {"ok": ask.confirm("Routed?")}

    mcp.expose(routed)
    app.include_router(router)

    with MCPTestClient(app) as client:
        assert client.call_tool("wipe", answer=lambda q: True)["content"][0]["text"] == "wiped"
        assert log == ["rollback", "commit"]
        assert client.call_tool("routed", answer=lambda q: True)["structuredContent"] == {"ok": True}
    assert app._inflight_http == 0


def test_an_error_handler_or_middleware_does_not_change_the_question():
    app, mcp, done, _ = make_app()
    seen: list = []

    async def log_all(req, call_next):
        try:
            return await call_next()
        except Exception:
            seen.append("exception")
            raise

    app.use(log_all)

    @app.exception_handler(Exception)
    async def anything(req, exc):
        seen.append("handler")
        return {"error": "x"}

    with MCPTestClient(app) as client:
        assert client.call_tool("cancel", {"order_id": 1}, answer=lambda q: False)["structuredContent"] == {"cancelled": False}
    assert seen == [] and done == []


def test_audit_records_the_question_and_the_answer():
    app, _, _, _ = make_app()
    log = app.use_audit()
    with MCPTestClient(app) as client:
        client.call_tool("cancel", {"order_id": 2}, answer=lambda q: False)
        calls = log.query(action="mcp.tool_call")
        questions = log.query(action="mcp.question")
    assert [(e.outcome, e.details["answers"]) for e in calls] == [("success", ["decline"])]
    assert [e.details["question"] for e in questions] == ["Cancel order 2?"]


def test_form_schema_rules():
    pydantic = pytest.importorskip("pydantic")
    from typing import Literal, Optional

    class Good(pydantic.BaseModel):
        name: str = pydantic.Field(min_length=1, description="who")
        size: Literal["s", "m"] = "m"
        note: Optional[str] = None
        ok: bool = True

    schema = form_schema(Good)
    assert schema["properties"]["size"] == {"enum": ["s", "m"], "type": "string", "default": "m", "title": "Size"}
    assert schema["properties"]["note"] == {"type": "string", "title": "Note"}
    assert schema["required"] == ["name"]

    class Nested(pydantic.BaseModel):
        inner: Good

    with pytest.raises(ValueError, match="only text, number"):
        form_schema(Nested)
    with pytest.raises(TypeError):
        form_schema(dict)


# -- the older protocol's questions ------------------------------------------------------

def test_initialize_gives_a_session_only_when_it_is_needed():
    app, _, _, _ = make_app()
    plain = Cheema()
    plain.add_mcp("/mcp")

    def initialize(target, capabilities):
        body = message("initialize", {"protocolVersion": "2025-11-25", "capabilities": capabilities})
        return TestClient(target).post("/mcp", json=body, headers={"accept": ACCEPT}).headers.get("mcp-session-id")

    assert initialize(app, {"elicitation": {}}).startswith("cheema-elicit-")
    assert initialize(app, {}) is None
    assert initialize(plain, {"elicitation": {}}) is None


def test_legacy_question_over_the_stream():
    app, mcp, done, _ = make_app()

    async def run():
        body, headers = legacy("refund", request_id=4)
        call = Call(app, body, headers)
        first = await call.event()
        assert first["method"] == "elicitation/create" and first["params"]["message"] == "Refund?"
        assert (await answer(app, first["id"], {"action": "accept", "content": {}}))[0] == 202
        second = await call.event()
        assert second["params"]["message"] == "Why?" and second["id"] != first["id"]
        assert (await answer(app, second["id"], {"action": "accept", "content": {"reason": "late"}}))[0] == 202
        final = await call.event()
        assert final["id"] == 4 and final["result"]["structuredContent"] == {"refunded": True, "reason": "late", "count": 1}
        await call.task

    asyncio.run(run())
    assert done == ["refund"]
    nothing_left(app, mcp)


@pytest.mark.parametrize("reply,text", [({"action": "bogus"}, "couldn't get an answer"), (None, "couldn't get an answer")])
def test_legacy_bad_answers_run_nothing(reply, text):
    app, mcp, done, _ = make_app()

    async def run():
        call = Call(app, *legacy("cancel", {"order_id": 1}))
        question = await call.event()
        if reply is None:
            body = {"jsonrpc": "2.0", "id": question["id"], "error": {"code": -1, "message": "no"}}
            other = Call(app, body, {"mcp-session-id": SESSION})
            await other.chunk()
        else:
            await answer(app, question["id"], reply)
        final = await call.event()
        assert final["result"]["isError"] and text in final["result"]["content"][0]["text"]

    asyncio.run(run())
    assert done == []
    nothing_left(app, mcp)


def test_legacy_answer_from_another_caller_is_refused_and_unanswered_questions_expire():
    app, mcp, done, _ = make_app(elicitation_timeout=0.3)

    async def run():
        body, headers = legacy("cancel", {"order_id": 1})
        call = Call(app, body, {**headers, "authorization": "Bearer ann"})
        question = await call.event()
        status, _ = await answer(app, question["id"], {"action": "accept"}, {"authorization": "Bearer bob"})
        assert status == 400
        status, _ = await answer(app, "cheema-ask-guess", {"action": "accept"})
        assert status == 400
        final = await call.event()
        assert "No answer arrived" in final["result"]["content"][0]["text"]

    asyncio.run(run())
    assert done == []
    nothing_left(app, mcp)


def test_legacy_client_leaving_while_asked_runs_nothing():
    app, mcp, done, _ = make_app()

    async def run():
        call = Call(app, *legacy("cancel", {"order_id": 1}))
        await call.event()
        call.leave.set()
        await asyncio.wait_for(call.task, 5)

    asyncio.run(run())
    assert done == []
    nothing_left(app, mcp)


def test_waiting_questions_are_limited_but_an_admitted_call_is_not_cut_off():
    app = Cheema(max_concurrency=4)  # one call may wait
    mcp = app.add_mcp("/mcp", allow_writes=True)

    @mcp.expose()
    @app.post("/two")
    def two(ask: Elicit = Depends(mcp_elicit)):
        """Two questions."""
        return {"a": ask.confirm("one?"), "b": ask.confirm("two?")}

    async def run():
        first = Call(app, *legacy("two", request_id=1))
        question = await first.event()
        second = Call(app, *legacy("two", request_id=2))
        assert "Too many questions" in (await second.json())["result"]["content"][0]["text"]
        await answer(app, question["id"], {"action": "accept"})
        await answer(app, (await first.event())["id"], {"action": "accept"})
        assert (await first.event())["result"]["structuredContent"] == {"a": True, "b": True}
        await first.task

    asyncio.run(run())
    nothing_left(app, mcp)


def test_stdio_passes_progress_and_questions_on():
    app, mcp, done, _ = make_app()

    async def run():
        written: list = []
        session: dict = {}

        def write(line):
            written.append(json.loads(line))
            if written[-1].get("method") == "elicitation/create":
                reply = {"jsonrpc": "2.0", "id": written[-1]["id"], "result": {"action": "accept"}}
                asyncio.ensure_future(handle_line(app, mcp, json.dumps(reply), None, session=session))

        init = message("initialize", {"protocolVersion": "2025-11-25", "capabilities": {"elicitation": {}}})
        await handle_line(app, mcp, json.dumps(init), None, session=session, write=write)
        assert session["id"].startswith("cheema-elicit-")
        body = message("tools/call", {"name": "cancel", "arguments": {"order_id": 8}}, 2)
        final = await handle_line(app, mcp, json.dumps(body), None, session=session, write=write)
        assert json.loads(final)["result"]["structuredContent"] == {"cancelled": True}
        body = message("tools/call", {"name": "report", "arguments": {"steps": 2}, "_meta": {"progressToken": "p"}}, 3)
        final = await handle_line(app, mcp, json.dumps(body), None, session=session, write=write)
        assert json.loads(final)["id"] == 3
        assert [m["method"] for m in written] == ["elicitation/create", "notifications/progress", "notifications/progress"]

    asyncio.run(run())
    assert done == [8, "report"]


def test_many_calls_at_once_leave_nothing_behind():
    app, mcp, done, stopped = make_app()

    async def one(i):
        kind = i % 4
        if kind == 0:
            call = Call(app, *modern("report", {"pause": 0.001}, {"progressToken": i}, request_id=i))
            events = []
            while (event := await call.event()) is not None:
                events.append(event)
            assert [e["params"]["progressToken"] for e in events[:-1]] == [i, i, i] and events[-1]["id"] == i
        elif kind == 1:
            call = Call(app, *legacy("cancel", {"order_id": i}, request_id=i))
            event = await call.event()
            if event.get("method"):
                await answer(app, event["id"], {"action": "accept"})
                assert (await call.event())["result"]["structuredContent"] == {"cancelled": True}
        elif kind == 2:
            call = Call(app, *modern("cancel", {"order_id": i}, CAPS, request_id=i))
            asked = (await call.json())["result"]
            call = Call(app, *modern("cancel", {"order_id": i}, CAPS, request_id=i, requestState=asked["requestState"], inputResponses={"q1": {"action": "accept"}}))
            assert (await call.json())["result"]["structuredContent"] == {"cancelled": True}
        else:
            call = Call(app, *modern("report", {"steps": 20, "pause": 0.01}, {"progressToken": i}, request_id=i))
            await call.event()
            call.leave.set()
            await call.task

    async def run():
        started = time.monotonic()
        await asyncio.gather(*(one(i) for i in range(1, 201)))
        await asyncio.sleep(0.05)
        assert len(asyncio.all_tasks()) == 1
        assert time.monotonic() - started < 30

    asyncio.run(run())
    nothing_left(app, mcp)
    assert app._sem._value == 200
    assert len(stopped) == 50


def test_new_options_are_checked():
    with pytest.raises(ValueError, match="elicitation_timeout"):
        Cheema().add_mcp(elicitation_timeout=0)
    with pytest.raises(ValueError, match="state_secret"):
        Cheema().add_mcp(state_secret="short")


def test_used_answers_are_forgotten_once_they_expire(monkeypatch):
    app, mcp, _, _ = make_app(elicitation_timeout=60)
    client = TestClient(app)
    first = _ask_once(client, app, {"order_id": 1})
    _reply(client, first["requestState"], {"order_id": 1})
    assert len(mcp._answered) == 1
    real = time.time
    monkeypatch.setattr("cheema.mcp.server.time.time", lambda: real() + 100)
    mcp._use_once("another")
    assert len(mcp._answered) == 1


def test_stdio_loop_answers_questions_cancels_calls_and_ends_at_end_of_input():
    import io
    import queue

    from cheema.mcp.stdio import serve_stdio

    app, mcp, done, stopped = make_app()
    lines: "queue.Queue[str]" = queue.Queue()
    out: list = []

    def send(body):
        lines.put(json.dumps(body) + "\n")

    class Input:
        def readline(self):
            return lines.get(timeout=10)

    class Output(io.StringIO):
        def write(self, text):
            message_ = json.loads(text)
            out.append(message_)
            if message_.get("method") == "elicitation/create":
                if message_["params"]["message"].endswith("1?"):
                    send({"jsonrpc": "2.0", "id": message_["id"], "result": {"action": "accept"}})
                else:
                    lines.put("")  # the client goes away without answering
            if message_.get("method") == "notifications/progress":
                send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 3}})
            if message_.get("id") == 4:
                send(message("tools/call", {"name": "cancel", "arguments": {"order_id": 2}}, 5))

    send(message("initialize", {"protocolVersion": "2025-11-25", "capabilities": {"elicitation": {}}}))
    send(message("tools/call", {"name": "cancel", "arguments": {"order_id": 1}}, 2))
    send(message("tools/call", {"name": "report", "arguments": {"steps": 100, "pause": 0.02}, "_meta": {"progressToken": 9}}, 3))
    send(message("ping", {}, 4))

    asyncio.run(asyncio.wait_for(serve_stdio(app, mcp, stdin=Input(), stdout=Output()), 20))
    answers = [m["id"] for m in out if "result" in m]
    assert answers == [1, 2, 4, 5]  # the cancelled call got no reply
    assert done == [1] and stopped == ["report"]
    assert "left before answering" in out[-1]["result"]["content"][0]["text"]
    nothing_left(app, mcp)


def test_a_client_that_leaves_while_an_event_is_being_sent_still_stops_the_tool():
    app, mcp, done, stopped = make_app()

    class LeavesMidSend(Call):
        async def on_send(self):
            # gone before the send returns, as on a busy server
            self.leave.set()
            await asyncio.sleep(0.05)

    async def run():
        call = LeavesMidSend(app, *modern("report", {"steps": 50, "pause": 0.01}, {"progressToken": "p"}))
        await asyncio.wait_for(call.task, 10)
        await asyncio.sleep(0.05)

    asyncio.run(run())
    assert stopped == ["report"] and done == []
    nothing_left(app, mcp)


def test_the_test_client_gets_the_result_of_a_slow_call_with_progress():
    app, mcp, done, stopped = make_app()
    body, headers = modern("report", {"steps": 3, "pause": 0.02}, {"progressToken": "p"})
    reply = TestClient(app).post("/mcp", json=body, headers=headers)
    assert '"structuredContent":{"rows":3}' in reply.text
    assert done == ["report"] and stopped == []
    nothing_left(app, mcp)


def test_a_tool_that_reports_progress_may_run_past_the_apps_request_timeout():
    app = Cheema(title="slow", request_timeout=0.1)
    mcp = app.add_mcp("/mcp", timeout=5)

    async def work(progress: Progress):
        for step in range(3):
            await asyncio.sleep(0.1)
            progress(step + 1, 3)
        return {"ok": True}

    @mcp.expose()
    @app.get("/reporting")
    async def reporting(progress: Progress = Depends(mcp_progress)):
        """Reports."""
        return await work(progress)

    @mcp.tool()
    async def as_a_function(progress: Progress = Depends(mcp_progress)):
        """Reports too."""
        return await work(progress)

    @mcp.expose()
    @app.get("/silent")
    async def silent():
        """Says nothing."""
        await asyncio.sleep(0.3)
        return {"ok": True}

    agent = MCPTestClient(app)
    for name in ("reporting", "as_a_function"):
        assert agent.call_tool(name, progress=[].append)["structuredContent"] == {"ok": True}
        assert agent.call_tool(name)["structuredContent"] == {"ok": True}
    # other tools, and the same route over plain HTTP, keep the app's limit
    assert "408" in agent.call_tool("silent")["content"][0]["text"]
    assert TestClient(app).get("/reporting").status_code == 408
