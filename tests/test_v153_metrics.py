import json

import pytest

from cheema import (
    Cheema,
    MetricsMiddleware,
    OpenTelemetryTracingHook,
    PrometheusMiddleware,
    StreamingResponse,
    TestClient,
    TracingMiddleware,
)


def _app(**options):
    app, metrics = Cheema(), PrometheusMiddleware(**options)
    app.use_asgi(metrics)

    @app.get("/x")
    async def x():
        return 1

    return app, metrics


def test_requests_that_fail_are_counted():
    app, metrics = _app()

    @app.get("/export")
    async def export():
        async def rows():
            yield "a"
            raise RuntimeError("lost the database")

        return StreamingResponse(rows())

    def broken(inner):
        async def wrapped(scope, receive, send):
            if scope.get("path") == "/boom":
                raise RuntimeError("middleware")
            await inner(scope, receive, send)

        return wrapped

    app.use_asgi(broken)
    with TestClient(app) as client:
        for path in ("/export", "/boom", "/x"):
            try:
                client.get(path)
            except RuntimeError:
                pass
    assert metrics._total == {("GET", "/export", "200"): 1, ("GET", "__unmatched__", "500"): 1, ("GET", "/x", "200"): 1}


def test_totals_of_all_workers_have_no_process_label(tmp_path):
    app, metrics = _app(multiprocess_dir=str(tmp_path))
    own, _ = _app(multiprocess_dir=str(tmp_path), aggregate_workers=False)
    single, _ = _app()
    for a, labelled in ((app, False), (own, True), (single, True)):
        with TestClient(a) as client:
            client.get("/x")
            assert ('process="' in client.get("/metrics").text) is labelled


def test_worker_files_keep_a_route_with_a_bar_together(tmp_path):
    app, metrics = _app(multiprocess_dir=str(tmp_path), duration_buckets=[5.0])

    @app.get("/a|b")
    async def bar():
        return 1

    with TestClient(app) as client:
        client.get("/a|b")
    saved = json.loads(next(tmp_path.glob("*.json")).read_text())
    assert saved["totals"] == {"GET|/a|b|200": 1}  # the format of 1.5.2
    assert metrics._decode_totals(saved["totals"]) == {("GET", "/a|b", "200"): 1}
    assert metrics._decode_duration_buckets(saved["duration_buckets"]) == {("GET", "/a|b", 5.0): 1}
    assert metrics._decode_totals({"nonsense": 1, "GET|/x": 1}) == {}


class _Span:
    def __init__(self):
        self.attributes = {}

    def set_attribute(self, key, value):
        self.attributes[key] = value

    def record_exception(self, error):
        pass


class _Tracer:
    def __init__(self):
        self.spans = []

    def start_as_current_span(self, name, **kwargs):
        span = _Span()
        self.spans.append(span)

        class Manager:
            def __enter__(self):
                return span

            def __exit__(self, *exc):
                return None

        return Manager()


def test_spans_and_trace_attributes_carry_the_route():
    tracer, seen = _Tracer(), []

    class Hook(OpenTelemetryTracingHook):
        def on_request_start(self, scope, attributes):
            seen.append(attributes)
            ctx = super().on_request_start(scope, attributes)
            manager, span = ctx  # still a pair
            return ctx

    app = Cheema()
    app.use_asgi(TracingMiddleware(Hook(tracer)))

    @app.get("/items/{i}")
    async def item(i: int):
        return i

    with TestClient(app) as client:
        client.get("/items/7")
        client.get("/nope")
    assert tracer.spans[0].attributes["http.route"] == seen[0]["http.route"] == "/items/{i}"
    assert "http.route" not in tracer.spans[1].attributes and seen[1]["http.route"] is None


def test_a_hook_that_returns_its_own_pair_still_works():
    hook = OpenTelemetryTracingHook(_Tracer())
    manager, span = hook.on_request_start({"type": "http", "headers": []}, {})
    hook.on_request_end((manager, span), status_code=204, error=None)
    assert span.attributes == {"http.status_code": 204}


@pytest.mark.parametrize("method", ["GET", "ODD"])
def test_metric_events_keep_the_real_method(method):
    seen = []
    app = Cheema()
    app.use_asgi(MetricsMiddleware([seen.append]))
    with TestClient(app) as client:
        client.request(method, "/")
    assert seen[0].method == method
