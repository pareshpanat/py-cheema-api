import io
import json
import logging
from collections import namedtuple

import pytest

from cheema import JSONFormatter, configure_logging
from cheema.logs import LOG_FORMATS, RedactingFilter

KEY = "sk_live_abcdefghijklmnop1234"


@pytest.fixture
def buf():
    """A buffer, with the loggers put back afterwards."""
    watched = [logging.getLogger(n) for n in (None, "cheema", "cheema.access", "uvicorn.access")]
    saved = [(lg, list(lg.handlers), lg.level) for lg in watched]
    yield io.StringIO()
    for lg, handlers, level in saved:
        lg.handlers[:] = handlers
        lg.setLevel(level)


def record(msg="m", args=(), name="t", **extra):
    rec = logging.LogRecord(name, 20, "p", 1, msg, args, None)
    rec.__dict__.update(extra)
    return rec


@pytest.mark.parametrize("fmt", LOG_FORMATS)
def test_redacted_json_logs_hide_secrets_in_exceptions(fmt, buf):
    configure_logging(fmt, stream=buf).addFilter(RedactingFilter())
    try:
        raise RuntimeError("upstream refused key " + KEY)
    except RuntimeError as exc:
        logging.getLogger("t").error("call failed", exc_info=True, extra={"cause": exc})
    text = buf.getvalue()
    assert KEY not in text and "[redacted]" in text
    assert "RuntimeError" in text and "upstream refused key" in text


def test_json_logs_without_redaction_keep_the_exception_text(buf, monkeypatch):
    for handler in logging.getLogger().handlers:  # pytest's own: another test may have left a filter on them
        monkeypatch.setattr(handler, "filters", [])
    configure_logging("json", stream=buf)
    try:
        raise RuntimeError(KEY)
    except RuntimeError:
        logging.getLogger("t").exception("x")
    assert json.loads(buf.getvalue())["error"]["message"] == KEY


def test_redaction_reaches_objects_and_odd_containers():
    Pair = namedtuple("Pair", "a b")

    class Broken:
        def __str__(self):
            raise ValueError("no text")

    plain = object()
    when = ("a", 1)
    rec = record(err=ValueError(KEY), pair=Pair(KEY, 1), names={KEY}, deep=[{"e": ValueError(KEY)}], broken=Broken(), plain=plain, when=when, n=3)
    assert RedactingFilter().filter(rec) is True
    text = JSONFormatter("json").format(rec)
    assert KEY not in text
    assert json.loads(text)["pair"] == ["[redacted]", 1]
    assert rec.plain is plain and rec.when == when and rec.n == 3  # untouched when there is nothing to hide


def test_redaction_keeps_the_arguments_an_access_log_formatter_unpacks():
    for path in (f"/x?password={KEY}", "/x?password="):  # the second looks like "password= HTTP/1.1"
        rec = record('%s - "%s %s HTTP/%s" %d', ("1.2.3.4:5", "GET", path, "1.1", 200), name="uvicorn.access")
        RedactingFilter().filter(rec)
        addr, method, full_path, version, status = rec.args
        assert (addr, method, version, status) == ("1.2.3.4:5", "GET", "1.1", 200)
        assert KEY not in full_path and full_path.startswith("/x?password=")


def test_redaction_still_cleans_a_message_its_arguments_dont_explain():
    rec = record("failed: %s", (ValueError(KEY),))
    RedactingFilter().filter(rec)
    assert rec.getMessage() == "failed: [redacted]"
    rec = record("password=%s", ("hunter2secret",))
    RedactingFilter().filter(rec)
    assert "hunter2secret" not in rec.getMessage()
    rec = record("token %s for %s", (KEY, "bob"))
    RedactingFilter().filter(rec)
    assert rec.args == ("[redacted]", "bob")


@pytest.mark.parametrize("extra", [{"password": "hunter2"}, {"form": {"db_password": "hunter2", "n": 1}}, {"users": [{"api_key": "hunter2"}]}, {"form": {"password": ["hunter2"]}}, {"secret": b"hunter2"}])
def test_a_field_named_like_a_secret_is_hidden(buf, extra):
    configure_logging("json", stream=buf).addFilter(RedactingFilter())
    logging.getLogger("shop").warning("saved", extra={**extra, "session_hint": "blue", "token_count": 3})
    line = json.loads(buf.getvalue())
    assert "hunter2" not in buf.getvalue() and "[redacted]" in buf.getvalue()
    assert line["session_hint"] == "blue" and line["token_count"] == 3
