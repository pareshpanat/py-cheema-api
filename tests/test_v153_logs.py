import io
import json
import logging

import pytest

from cheema import (
    Cheema,
    JSONFormatter,
    LoggingMiddleware,
    RequestIDMiddleware,
    TestClient,
    configure_logging,
    get_request_id,
    log_event,
)
from cheema.logs import LOG_FORMATS, _full_path


@pytest.fixture
def buf():
    """A buffer, with the loggers put back afterwards."""
    watched = [logging.getLogger(n) for n in (None, "cheema", "cheema.access", "uvicorn.access")]
    saved = [(lg, list(lg.handlers), lg.level) for lg in watched]
    yield io.StringIO()
    for lg, handlers, level in saved:
        lg.handlers[:] = handlers
        lg.setLevel(level)


def lines(buf):
    return [json.loads(line) for line in buf.getvalue().splitlines()]


def record(msg="m", args=(), name="t", **extra):
    rec = logging.LogRecord(name, 20, "p", 1, msg, args, None)
    rec.__dict__.update(extra)
    return rec


# -- every line is one line of valid JSON ---------------------------------------------------------


@pytest.mark.parametrize("fmt", LOG_FORMATS)
def test_nan_and_half_surrogates_make_valid_lines(fmt, buf):
    def refuse(constant):
        raise AssertionError(constant)

    raw = io.BytesIO()
    configure_logging(fmt, stream=io.TextIOWrapper(raw, encoding="utf-8", write_through=True))
    logging.getLogger("t").warning("failed login for %s", "\ud800bob", extra={"ratio": float("nan"), "top": [float("inf"), 1.5]})
    data = json.loads(raw.getvalue(), parse_constant=refuse)
    assert "bob" in raw.getvalue().decode()
    flat = {**data, **data.get("attributes", {})}
    assert flat.get("ratio", flat.get("_ratio")) is None


def test_ordinary_text_stays_readable(buf):
    configure_logging("json", stream=buf)
    logging.getLogger("t").warning("grüße 日本", extra={"ratio": 1.5})
    assert "grüße 日本" in buf.getvalue() and lines(buf)[0]["ratio"] == 1.5


def test_plain_access_log_escapes_line_breaks_in_the_path(buf, caplog):
    app = Cheema()
    app.use_asgi(LoggingMiddleware())
    with caplog.at_level(20, "cheema.access"), TestClient(app) as client:
        client.get("/x\nERROR forged")  # what a server makes of %0A
        client.get("/café")
    first, second = (r for r in caplog.records if r.name == "cheema.access")
    assert first.getMessage().startswith("GET /x\\x0aERROR forged 404")
    assert first.http["path"] == "/x\nERROR forged"  # the field itself is exact
    assert second.getMessage().startswith("GET /café 404")


def test_root_path_is_written_once():
    def full(root, path, raw=None):
        return _full_path({"root_path": root, "path": path, **({"raw_path": raw} if raw else {})})

    assert full("", "/x") == "/x"
    assert full("/api", "/x", b"/x") == "/api/x"
    assert full("/api", "/x", b"/api/x") == "/api/x"
    assert full("/api", "/api/x", b"/api/x") == "/api/x"  # a server that leaves it in the path
    assert full("/api", "/api/x", b"/api/api/x") == "/api/api/x"  # a route that begins the same
    assert full("/api", "/apis", b"/apis") == "/api/apis"
    assert _full_path({"root_path": "/api", "path": "/api/x", "cheema.path_root": "/api"}) == "/api/api/x"


# -- settings -----------------------------------------------------------------------------------


@pytest.mark.parametrize("first", [True, False])
def test_changing_root_does_not_double_the_lines(first, buf):
    configure_logging("json", stream=buf, root=first)
    configure_logging("json", stream=buf, root=not first)
    logging.getLogger("cheema.events").warning("once")
    assert len(lines(buf)) == 1


def test_gelf_static_fields_get_the_underscore_and_json_ones_dont(buf):
    rec = record()
    gelf = json.loads(JSONFormatter("gelf", static_fields={"team": "a", "_zone": "z", "host": "h2"}).format(rec))
    assert gelf["_team"] == "a" and gelf["_zone"] == "z" and "team" not in gelf
    assert gelf["host"] != "h2"
    assert json.loads(JSONFormatter("json", static_fields={"team": "a"}).format(rec))["team"] == "a"


@pytest.mark.parametrize("fmt", ["datadog", "gcp", "otel"])
def test_an_http_field_that_is_no_dict_is_kept(fmt):
    assert "timeout while" in JSONFormatter(fmt).format(record(http="timeout while"))
    mapped = JSONFormatter(fmt).format(record(http={"method": "GET", "status_code": 200}))
    assert "GET" in mapped and '"status_code":200' not in mapped.replace('"http":{"method":"GET","status_code":200', "")


def test_log_event_takes_a_name_field(caplog):
    app = Cheema()
    with caplog.at_level(20, "cheema.events"):
        for fn in (log_event, app.log_event):
            fn("user.created", name="bob", self="x")
            fn(name="order.created", total=3)  # the event's own name, as before
            with pytest.raises(TypeError, match="name"):
                fn(total=3)
    events = [(r.event, getattr(r, "name_", None)) for r in caplog.records]
    assert events == [("user.created", "bob"), ("order.created", None)] * 2


# -- request IDs ----------------------------------------------------------------------------------


def _ids_app(*middleware):
    app = Cheema()
    for mw in middleware:
        app.use_asgi(mw)

    @app.get("/")
    async def root():
        return {"id": get_request_id()}

    return app


@pytest.mark.parametrize("logged", [False, True])
def test_request_id_options_work_with_the_access_log(logged, caplog):
    ids = RequestIDMiddleware(header_name="x-correlation-id", response_header_name="x-correlation-id", generator=lambda: "made")
    app = _ids_app(*([LoggingMiddleware()] if logged else []), ids)
    with caplog.at_level(20, "cheema.access"), TestClient(app) as client:
        reply = client.get("/", headers={"x-correlation-id": "caller"})
        assert reply.json()["id"] == reply.headers["x-correlation-id"] == "caller"
        assert client.get("/").json()["id"] == "made"


def test_access_line_carries_the_id_the_request_ended_up_with(buf):
    configure_logging("json", stream=buf)
    app = _ids_app(LoggingMiddleware(), RequestIDMiddleware(generator=lambda: "made"))
    with TestClient(app) as client:
        client.get("/")
    assert [x["request_id"] for x in lines(buf) if x["logger"] == "cheema.access"] == ["made"]
    assert get_request_id() is None


def test_default_request_id_middleware_keeps_the_logged_id():
    app = _ids_app(LoggingMiddleware(id_generator=lambda: "logs"), RequestIDMiddleware())
    with TestClient(app) as client:
        assert client.get("/").headers["x-request-id"] == "logs"
        assert client.get("/", headers={"x-request-id": "sent"}).headers["x-request-id"] == "sent"


def test_an_inner_request_id_middleware_reuses_the_outer_ones():
    app = _ids_app(RequestIDMiddleware(generator=lambda: "outer"), RequestIDMiddleware(generator=lambda: "inner"))
    with TestClient(app) as client:
        assert client.get("/").json()["id"] == "outer"


def test_a_mounted_app_and_the_access_line_agree_on_the_id(buf):
    configure_logging("json", stream=buf)
    child = _ids_app(RequestIDMiddleware(generator=lambda: "child"))
    app = Cheema()
    app.use_asgi(LoggingMiddleware())
    app.mount("/sub", child)
    with TestClient(app) as client:
        assert client.get("/sub/").json()["id"] == "child"
    assert [x["request_id"] for x in lines(buf) if x["logger"] == "cheema.access"] == ["child"]
