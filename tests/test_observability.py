import asyncio
import json
import tempfile

import pytest

from cheema import (
    Cheema,
    MetricsMiddleware,
    PrometheusMiddleware,
    Request,
    RequestIDMiddleware,
    StructuredLoggingMiddleware,
    TracingMiddleware,
    get_request_id,
)


async def run_http_events(app, method="GET", path="/", headers=None, body=b""):
    sent = []
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": b"",
        "headers": headers or [],
    }
    events = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        if events:
            return events.pop(0)
        return {"type": "http.disconnect"}

    async def send(msg):
        sent.append(msg)

    await app(scope, receive, send)
    return sent


def _body_from_events(events):
    return b"".join(x.get("body", b"") for x in events if x["type"] == "http.response.body")


def test_request_id_middleware_context_and_header():
    app = Cheema()
    app.use_asgi(RequestIDMiddleware())

    @app.get("/rid")
    async def rid_endpoint(req: Request):
        return {"scope_rid": req.request_id, "ctx_rid": get_request_id()}

    events = asyncio.run(run_http_events(app, path="/rid"))
    start = next(x for x in events if x["type"] == "http.response.start")
    headers = dict(start["headers"])
    request_id = headers.get(b"x-request-id")
    assert request_id is not None
    payload = json.loads(_body_from_events(events).decode("utf-8"))
    assert payload["scope_rid"] == request_id.decode("latin1")
    assert payload["ctx_rid"] == request_id.decode("latin1")


def test_structured_logging_hook_receives_event():
    app = Cheema()
    events = []
    app.use_asgi(RequestIDMiddleware())
    app.use_asgi(StructuredLoggingMiddleware(lambda event: events.append(event)))

    @app.get("/ok")
    async def ok():
        return {"ok": True}

    asyncio.run(run_http_events(app, path="/ok"))
    assert len(events) == 1
    evt = events[0]
    assert evt.route == "/ok"
    assert evt.status_code == 200
    assert evt.request_id is not None
    assert evt.duration_ms >= 0


def test_metrics_hook_has_route_labels_and_status():
    app = Cheema()
    seen = []
    app.use_asgi(MetricsMiddleware([lambda event: seen.append(event)]))

    @app.get("/users/{user_id}")
    async def user(user_id: int):
        return {"id": user_id}

    asyncio.run(run_http_events(app, path="/users/7"))
    assert len(seen) == 1
    evt = seen[0]
    assert evt.method == "GET"
    assert evt.route == "/users/{user_id}"
    assert evt.status_code == 200
    assert evt.duration_ms >= 0


def test_prometheus_middleware_records_and_exposes_metrics():
    app = Cheema()
    app.use_asgi(PrometheusMiddleware(endpoint="/metrics"))

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    asyncio.run(run_http_events(app, path="/ping"))
    metrics_events = asyncio.run(run_http_events(app, path="/metrics"))
    body = _body_from_events(metrics_events).decode("utf-8")
    assert "cheema_requests_total" in body
    assert 'route="/ping"' in body
    assert "cheema_request_duration_seconds_bucket" in body


def test_prometheus_middleware_aggregates_worker_snapshots():
    with tempfile.TemporaryDirectory() as tmp:
        app = Cheema()
        app.use_asgi(PrometheusMiddleware(endpoint="/metrics", multiprocess_dir=tmp, aggregate_workers=True, include_process_label=False))

        @app.get("/ping")
        async def ping():
            return {"ok": True}

        asyncio.run(run_http_events(app, path="/ping"))
        asyncio.run(run_http_events(app, path="/ping"))

        # Simulate another worker snapshot file.
        other = {
            "totals": {"GET|/ping|200": 3},
            "duration_count": {"GET|/ping": 3},
            "duration_sum": {"GET|/ping": 0.03},
            "duration_buckets": {"GET|/ping|0.1": 3},
        }
        with open(f"{tmp}/cheema-metrics-other.json", "w", encoding="utf-8") as fh:
            json.dump(other, fh)

        metrics_events = asyncio.run(run_http_events(app, path="/metrics"))
        body = _body_from_events(metrics_events).decode("utf-8")
        # 2 local + 3 simulated worker
        assert 'cheema_requests_total{method="GET",route="/ping",status="200"} 5' in body


def test_tracing_hook_lifecycle():
    app = Cheema()
    started = []
    ended = []

    class Hook:
        def on_request_start(self, scope, attributes):
            started.append((scope.get("path"), attributes))
            return {"path": scope.get("path")}

        def on_request_end(self, ctx, *, status_code, error):
            ended.append((ctx["path"], status_code, error))

    app.use_asgi(TracingMiddleware(Hook()))

    @app.get("/trace")
    async def trace():
        return {"ok": True}

    asyncio.run(run_http_events(app, path="/trace"))
    assert len(started) == 1
    assert started[0][0] == "/trace"
    assert len(ended) == 1
    assert ended[0][0] == "/trace"
    assert ended[0][1] == 200
    assert ended[0][2] is None


class _FakeSpan:
    def __init__(self):
        self.attributes = {}

    def set_attribute(self, key, value):
        self.attributes[key] = value

    def record_exception(self, exc):
        pass


class _FakeCM:
    def __init__(self, span):
        self.span = span

    def __enter__(self):
        return self.span

    def __exit__(self, *exc):
        return False


class _KwargTracer:
    def __init__(self):
        self.calls = []

    def start_as_current_span(self, name, **kwargs):
        self.calls.append((name, kwargs))
        return _FakeCM(_FakeSpan())


class _NameOnlyTracer:
    def __init__(self):
        self.names = []

    def start_as_current_span(self, name):
        self.names.append(name)
        return _FakeCM(_FakeSpan())


def _trace_app(hook):
    app = Cheema()
    app.use_asgi(TracingMiddleware(hook))

    @app.get("/t")
    async def t():
        return {"ok": True}

    return app


TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"


def test_otel_hook_passes_extracted_context_from_custom_propagator():
    from cheema import OpenTelemetryTracingHook

    seen = []

    class Propagator:
        def extract(self, carrier):
            seen.append(dict(carrier))
            return {"parent": carrier.get("traceparent")}

    tracer = _KwargTracer()
    app = _trace_app(OpenTelemetryTracingHook(tracer, propagator=Propagator()))
    asyncio.run(run_http_events(app, path="/t", headers=[(b"traceparent", TRACEPARENT.encode())]))
    name, kwargs = tracer.calls[0]
    assert name == "cheema.request"
    assert kwargs["context"] == {"parent": TRACEPARENT}
    assert seen[0]["traceparent"] == TRACEPARENT


def test_otel_hook_accepts_callable_propagator_and_can_be_disabled():
    from cheema import OpenTelemetryTracingHook

    tracer = _KwargTracer()
    app = _trace_app(OpenTelemetryTracingHook(tracer, propagator=lambda carrier: "ctx"))
    asyncio.run(run_http_events(app, path="/t"))
    assert tracer.calls[0][1]["context"] == "ctx"

    off = _KwargTracer()
    app = _trace_app(OpenTelemetryTracingHook(off, propagator=False))
    asyncio.run(run_http_events(app, path="/t", headers=[(b"traceparent", TRACEPARENT.encode())]))
    assert "context" not in off.calls[0][1]


def test_otel_hook_works_with_tracer_that_takes_only_a_name():
    from cheema import OpenTelemetryTracingHook

    tracer = _NameOnlyTracer()
    app = _trace_app(OpenTelemetryTracingHook(tracer, propagator=lambda carrier: "ctx"))
    sent = asyncio.run(run_http_events(app, path="/t"))
    assert tracer.names == ["cheema.request"]
    assert any(m.get("status") == 200 for m in sent)


def test_otel_hook_continues_incoming_trace_with_real_sdk():
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )
    from opentelemetry.trace import SpanKind

    from cheema import OpenTelemetryTracingHook

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    app = _trace_app(OpenTelemetryTracingHook(provider.get_tracer("test")))
    asyncio.run(run_http_events(app, path="/t", headers=[(b"traceparent", TRACEPARENT.encode())]))
    asyncio.run(run_http_events(app, path="/t"))
    continued, fresh = exporter.get_finished_spans()
    assert continued.kind == SpanKind.SERVER
    assert format(continued.context.trace_id, "032x") == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert format(continued.parent.span_id, "016x") == "00f067aa0ba902b7"
    assert fresh.parent is None
