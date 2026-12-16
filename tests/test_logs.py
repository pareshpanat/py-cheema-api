import asyncio
import io
import json
import logging

import pytest

from cheema import (
    Cheema,
    CheemaSettings,
    CSRFMiddleware,
    InMemoryJobQueue,
    JSONFormatter,
    LoggingMiddleware,
    RateLimitMiddleware,
    RequestIDMiddleware,
    RetryPolicy,
    TestClient,
    configure_logging,
    get_trace_context,
    log_event,
)
from cheema.logs import parse_traceparent

TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"


@pytest.fixture
def log_buffer():
    """Route every logger to a JSON handler on a buffer, and restore logging afterwards."""
    root = logging.getLogger()
    old_handlers, old_level = list(root.handlers), root.level
    buf = io.StringIO()

    def setup(fmt="json", **kwargs):
        buf.seek(0)
        buf.truncate()
        configure_logging(fmt, stream=buf, **kwargs)
        return buf

    yield setup
    for h in list(root.handlers):
        if h not in old_handlers:
            root.removeHandler(h)
    root.setLevel(old_level)


def lines(buf):
    return [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]


def test_parse_traceparent_accepts_valid_and_rejects_bad_headers():
    assert parse_traceparent(TRACEPARENT) == ("0af7651916cd43dd8448eb211c80319c", "b7ad6b7169203331", True)
    assert parse_traceparent("00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-00")[2] is False
    for bad in (None, "", "garbage", "00-" + "0" * 32 + "-b7ad6b7169203331-01", "00-0af7651916cd43dd8448eb211c80319c-" + "0" * 16 + "-01", "ff-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01", "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01-extra", "00-XYZ7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"):
        assert parse_traceparent(bad) is None
    # A future version may add fields.
    assert parse_traceparent("01-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01-more") is not None


def test_handler_log_lines_carry_request_and_trace_ids(log_buffer):
    buf = log_buffer("json")
    app = Cheema()
    app.use_asgi(LoggingMiddleware(access_log=False))
    log = logging.getLogger("myapp.orders")

    @app.get("/orders")
    async def orders():
        log.info("listing orders", extra={"count": 3})
        ctx = get_trace_context()
        return {"trace": ctx.trace_id, "span": ctx.span_id, "parent": ctx.parent_span_id, "out": ctx.traceparent()}

    client = TestClient(app)
    res = client.get("/orders", headers={"x-request-id": "req-1", "traceparent": TRACEPARENT})
    body = res.json()
    assert body["trace"] == "0af7651916cd43dd8448eb211c80319c"
    assert body["parent"] == "b7ad6b7169203331"
    assert body["span"] != "b7ad6b7169203331" and len(body["span"]) == 16
    assert body["out"] == f"00-{body['trace']}-{body['span']}-01"
    (line,) = lines(buf)
    assert line["message"] == "listing orders"
    assert line["level"] == "INFO" and line["logger"] == "myapp.orders"
    assert line["request_id"] == "req-1"
    assert line["trace_id"] == body["trace"] and line["span_id"] == body["span"]
    assert line["count"] == 3
    assert line["timestamp"].endswith("Z")

    # Without a traceparent header a new trace starts for each request.
    first = client.get("/orders").json()
    second = client.get("/orders").json()
    assert first["trace"] != second["trace"] and first["parent"] is None
    assert get_trace_context() is None


def test_access_log_line(log_buffer):
    buf = log_buffer("json")
    app = Cheema()
    app.use_asgi(LoggingMiddleware())

    @app.get("/items/{item_id}")
    async def item(item_id: int):
        return {"id": item_id}

    @app.get("/boom")
    async def boom():
        raise RuntimeError("kaput")

    client = TestClient(app)
    client.get("/items/7?full=1", headers={"user-agent": "pytest-agent"})
    access = [x for x in lines(buf) if x["logger"] == "cheema.access"]
    assert len(access) == 1
    http = access[0]["http"]
    assert http["method"] == "GET" and http["path"] == "/items/7" and http["query"] == "full=1"
    assert http["route"] == "/items/{item_id}"
    assert http["status_code"] == 200
    assert http["response_size"] == len(b'{"id":7}')
    assert http["user_agent"] == "pytest-agent"
    assert http["duration_ms"] >= 0
    assert access[0]["level"] == "INFO"
    assert access[0]["message"].startswith("GET /items/7?full=1 200 ")

    buf.seek(0)
    buf.truncate()
    assert client.get("/boom").status_code == 500
    out = lines(buf)
    error = next(x for x in out if x["logger"] == "cheema.error")
    assert error["level"] == "ERROR"
    assert error["error"]["kind"] == "RuntimeError" and "kaput" in error["error"]["stack"]
    assert error["route"] == "/boom"
    access = next(x for x in out if x["logger"] == "cheema.access")
    assert access["level"] == "ERROR" and access["http"]["status_code"] == 500
    assert error["request_id"] == access["request_id"]


def test_skip_paths_and_request_id_middleware_share_one_id(log_buffer):
    buf = log_buffer("json")
    app = Cheema()
    app.use_asgi(LoggingMiddleware(skip_paths=["/health"]))
    app.use_asgi(RequestIDMiddleware())

    @app.get("/health")
    async def health():
        return {"ok": True}

    @app.get("/work")
    async def work():
        return {"ok": True}

    client = TestClient(app)
    client.get("/health")
    res = client.get("/work")
    (access,) = [x for x in lines(buf) if x["logger"] == "cheema.access"]
    assert access["http"]["path"] == "/work"
    assert res.headers["x-request-id"] == access["request_id"]


def test_cheema_log_format_installs_handler_and_access_log(capsys):
    root = logging.getLogger()
    before = list(root.handlers)
    try:
        app = Cheema(title="orders", version="2.0", log_format="datadog")
        Cheema(title="orders", version="2.0", log_format="datadog")  # a second app replaces, not adds
        installed = [h for h in root.handlers if h not in before]
        assert len(installed) == 1
        assert isinstance(installed[0].formatter, JSONFormatter)
        assert installed[0].formatter.preset == "datadog"

        @app.get("/")
        async def index():
            return {"ok": True}

        TestClient(app).get("/", headers={"traceparent": TRACEPARENT})
        out = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
        access = next(x for x in out if x["logger"]["name"] == "cheema.access")
        assert access["service"] == "orders"
        assert access["dd"]["service"] == "orders" and access["dd"]["version"] == "2.0"
        assert access["dd"]["trace_id"] == str(int("8448eb211c80319c", 16))
        assert access["http"]["status_code"] == 200 and access["http"]["url_details"]["path"] == "/"
        assert access["duration"] >= 0
    finally:
        for h in list(root.handlers):
            if h not in before:
                root.removeHandler(h)


def test_access_log_false_keeps_context_without_lines(log_buffer):
    buf = log_buffer("json")
    root = logging.getLogger()
    before = list(root.handlers)
    app = Cheema(log_format="json", access_log=False)
    # Cheema(log_format=...) installed its own stdout handler in place of the buffer one.
    for h in list(root.handlers):
        if h not in before:
            root.removeHandler(h)
    buf = log_buffer("json")

    @app.get("/")
    async def index():
        logging.getLogger("x").warning("hello")
        return {"ok": True}

    TestClient(app).get("/")
    out = lines(buf)
    assert [x["message"] for x in out] == ["hello"]
    assert out[0]["trace_id"]


def _record(name="app", msg="hello", level=logging.INFO, exc=False, **extra):
    exc_info = None
    if exc:
        try:
            raise ValueError("bad value")
        except ValueError:
            import sys

            exc_info = sys.exc_info()
    rec = logging.LogRecord(name, level, "/src/app.py", 42, msg, None, exc_info, func="handler")
    rec.request_id = "rid"
    rec.trace_id = "0af7651916cd43dd8448eb211c80319c"
    rec.span_id = "b7ad6b7169203331"
    rec.trace_sampled = True
    for k, v in extra.items():
        setattr(rec, k, v)
    return rec


HTTP = {"method": "GET", "path": "/a", "query": "x=1", "url": "http://h/a?x=1", "route": "/a", "status_code": 200, "duration_ms": 12.5, "response_size": 10, "client_ip": "1.2.3.4", "user_agent": "ua", "protocol": "HTTP/1.1"}


def test_presets_field_names():
    fmt = lambda preset, **kw: json.loads(JSONFormatter(preset, service="svc", version="1.2", environment="prod", host="host1", **kw).format(_record(**kw.pop("record", {}))))  # noqa: E731

    dd = json.loads(JSONFormatter("datadog", service="svc", version="1.2", environment="prod").format(_record(http=HTTP)))
    assert dd["status"] == "info"
    assert dd["dd"] == {"trace_id": str(int("8448eb211c80319c", 16)), "span_id": str(int("b7ad6b7169203331", 16)), "service": "svc", "env": "prod", "version": "1.2"}
    assert dd["network"]["client"]["ip"] == "1.2.3.4" and dd["duration"] == 12_500_000
    assert dd["http"]["useragent"] == "ua"

    nr = fmt("newrelic")
    assert nr["trace.id"] == "0af7651916cd43dd8448eb211c80319c" and nr["span.id"] == "b7ad6b7169203331"
    assert nr["entity.name"] == "svc" and nr["hostname"] == "host1" and isinstance(nr["timestamp"], int)

    gelf = json.loads(JSONFormatter("gelf", host="host1").format(_record(level=logging.ERROR, exc=True, id=5, http=HTTP)))
    assert gelf["version"] == "1.1" and gelf["host"] == "host1" and gelf["level"] == 3
    assert gelf["short_message"] == "hello" and "bad value" in gelf["full_message"]
    assert gelf["_trace_id"] == "0af7651916cd43dd8448eb211c80319c"
    assert "_id" not in gelf and gelf["_id_"] == 5
    assert gelf["_http_status_code"] == 200
    assert all(k.startswith("_") for k in gelf if k not in ("version", "host", "short_message", "full_message", "timestamp", "level"))

    gcp = json.loads(JSONFormatter("gcp", project="proj").format(_record(level=logging.WARNING, http=HTTP)))
    assert gcp["severity"] == "WARNING"
    assert gcp["logging.googleapis.com/trace"] == "projects/proj/traces/0af7651916cd43dd8448eb211c80319c"
    assert gcp["logging.googleapis.com/spanId"] == "b7ad6b7169203331"
    assert gcp["logging.googleapis.com/trace_sampled"] is True
    assert gcp["httpRequest"]["latency"] == "0.012500s" and gcp["httpRequest"]["responseSize"] == "10"
    assert gcp["logging.googleapis.com/sourceLocation"]["line"] == "42"

    az = json.loads(JSONFormatter("azure").format(_record(level=logging.DEBUG)))
    assert az["level"] == "Verbose"
    assert az["operation_Id"] == "0af7651916cd43dd8448eb211c80319c" and az["operation_ParentId"] == "b7ad6b7169203331"

    otel = json.loads(JSONFormatter("otel", service="svc").format(_record(level=logging.ERROR, exc=True, http=HTTP)))
    assert otel["severity_number"] == 17 and otel["body"] == "hello" and otel["trace_flags"] == "01"
    assert otel["resource"]["service.name"] == "svc"
    assert otel["attributes"]["http.response.status_code"] == 200 and otel["attributes"]["exception.type"] == "ValueError"

    cw = json.loads(JSONFormatter("cloudwatch", static_fields={"team": "core"}).format(_record()))
    assert cw["trace_id"] == "0af7651916cd43dd8448eb211c80319c" and cw["team"] == "core"

    with pytest.raises(ValueError):
        JSONFormatter("splunk")


def test_formatter_without_filter_reads_context_and_handles_odd_values():
    fmt = JSONFormatter("json")
    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "value %s", ("a",), None)
    rec.payload = {"when": __import__("datetime").datetime(2026, 1, 1), "items": {1, 2}, "obj": object()}
    out = json.loads(fmt.format(rec))
    assert out["message"] == "value a" and "request_id" not in out
    assert out["payload"]["when"].startswith("2026-01-01")
    assert sorted(out["payload"]["items"]) == [1, 2]


def test_named_events_and_app_log_event(log_buffer):
    buf = log_buffer("json")
    app = Cheema(title="shop", version="3")
    app.use_asgi(LoggingMiddleware(access_log=False))

    @app.post("/orders")
    async def create():
        app.log_event("order.created", order_id=17, total=9.5, message="Order 17 created")
        return {"ok": True}

    with TestClient(app) as client:
        client.post("/orders")
    log_event("cache.warmed", level=logging.DEBUG)  # below INFO: not written
    events = [x for x in lines(buf) if x["logger"] == "cheema.events"]
    assert [e["event"] for e in events] == ["app.startup", "order.created", "app.shutdown"]
    created = events[1]
    assert created["message"] == "Order 17 created" and created["order_id"] == 17 and created["total"] == 9.5
    assert created["request_id"] and created["trace_id"]
    assert events[0]["title"] == "shop" and events[0]["version"] == "3"


def test_builtin_events_for_rate_limits_csrf_jobs_and_failed_startup(log_buffer):
    buf = log_buffer("json")
    app = Cheema()
    app.use_asgi(RateLimitMiddleware(max_requests=1, window_seconds=60))

    @app.get("/")
    async def index():
        return {"ok": True}

    client = TestClient(app)
    client.get("/")
    assert client.get("/").status_code == 429

    csrf_app = Cheema()
    csrf_app.use_asgi(CSRFMiddleware())

    @csrf_app.post("/form")
    async def form():
        return {"ok": True}

    assert TestClient(csrf_app).post("/form").status_code == 403

    async def jobs():
        queue = InMemoryJobQueue()

        async def explode(payload):
            raise RuntimeError("no")

        queue.register("explode", explode)
        await queue.start()
        await queue.enqueue("explode", {}, retry=RetryPolicy(max_retries=0))
        await queue.join(timeout=2)
        await queue.stop()

    asyncio.run(jobs())

    bad = Cheema()

    @bad.on_event("startup")
    async def fail():
        raise RuntimeError("db down")

    with pytest.raises(RuntimeError):
        with TestClient(bad):
            pass

    events = {x["event"]: x for x in lines(buf) if x["logger"] == "cheema.events"}
    assert events["rate_limit.exceeded"]["level"] == "WARNING" and events["rate_limit.exceeded"]["limit"] == 1
    assert events["csrf.rejected"]["reason"] == "missing" and events["csrf.rejected"]["path"] == "/form"
    assert events["job.failed"]["level"] == "ERROR" and events["job.failed"]["job_name"] == "explode"
    assert events["job.failed"]["error_kind"] == "RuntimeError"
    assert events["app.startup_failed"]["error_message"] == "db down"


def test_nothing_printed_when_logging_is_not_configured(capsys):
    app = Cheema()

    @app.get("/boom")
    async def boom():
        raise RuntimeError("quiet")

    TestClient(app).get("/boom")
    log_event("rate_limit.exceeded", level=logging.WARNING)
    captured = capsys.readouterr()
    assert captured.err == "" and captured.out == ""


def test_configure_logging_options(log_buffer):
    buf = io.StringIO()
    root = logging.getLogger()
    before = list(root.handlers)
    cheema_logger = logging.getLogger("cheema")
    try:
        handler = configure_logging("json", stream=buf, root=False, level=logging.WARNING, static_fields={"env": "test"})
        assert handler in cheema_logger.handlers and handler not in root.handlers
        log_event("info.only")
        log_event("warn.event", level=logging.WARNING)
        (line,) = lines(buf)
        assert line["event"] == "warn.event" and line["env"] == "test"
        with pytest.raises(ValueError):
            configure_logging("json", stream=buf, level="LOUD")
    finally:
        for h in list(cheema_logger.handlers):
            if getattr(h, "_cheema_installed", False):
                cheema_logger.removeHandler(h)
        cheema_logger.setLevel(logging.NOTSET)
        for h in list(root.handlers):
            if h not in before:
                root.removeHandler(h)


def test_settings_read_logging_from_env(monkeypatch):
    monkeypatch.setenv("CHEEMA_LOG_FORMAT", "gcp")
    monkeypatch.setenv("CHEEMA_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("CHEEMA_ACCESS_LOG", "false")
    settings = CheemaSettings.from_env()
    kwargs = settings.to_cheema_kwargs()
    assert kwargs["log_format"] == "gcp" and kwargs["log_level"] == "DEBUG" and kwargs["access_log"] is False
    monkeypatch.delenv("CHEEMA_LOG_FORMAT")
    monkeypatch.delenv("CHEEMA_ACCESS_LOG")
    kwargs = CheemaSettings.from_env().to_cheema_kwargs()
    assert kwargs["log_format"] is None and kwargs["access_log"] is None


def test_otel_span_wins_when_opentelemetry_is_loaded(monkeypatch):
    import sys
    import types

    class Ctx:
        is_valid = True
        trace_id = int("0af7651916cd43dd8448eb211c80319c", 16)
        span_id = int("00f067aa0ba902b7", 16)
        trace_flags = 1

    class Span:
        def get_span_context(self):
            return Ctx()

    fake = types.ModuleType("opentelemetry.trace")
    fake.get_current_span = lambda: Span()
    monkeypatch.setitem(sys.modules, "opentelemetry.trace", fake)
    ctx = get_trace_context()
    assert ctx.trace_id == "0af7651916cd43dd8448eb211c80319c" and ctx.span_id == "00f067aa0ba902b7" and ctx.sampled


def test_access_log_hides_secret_query_values_and_keeps_errors_at_warning(log_buffer):
    import logging as _logging

    buf = log_buffer("json")
    app = Cheema()
    app.use_asgi(LoggingMiddleware())

    @app.get("/reset")
    async def reset():
        return {"ok": True}

    @app.get("/boom")
    async def boom():
        raise RuntimeError("kaput")

    client = TestClient(app)
    client.get("/reset?token=abc123&user=7&Password=hunter2")
    access = [x for x in lines(buf) if x["logger"] == "cheema.access"][-1]
    assert access["http"]["query"] == "token=***&user=7&Password=***"
    assert "abc123" not in access["message"] and "hunter2" not in access["http"]["url"]

    access_logger = _logging.getLogger("cheema.access")
    old = access_logger.level
    access_logger.setLevel(_logging.WARNING)
    try:
        buf.seek(0)
        buf.truncate()
        client.get("/reset")
        client.get("/boom")
        out = [x for x in lines(buf) if x["logger"] == "cheema.access"]
        assert [x["http"]["status_code"] for x in out] == [500]
    finally:
        access_logger.setLevel(old)
