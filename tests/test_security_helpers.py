"""Safe outbound HTTP, log redaction, webhook checks, upload checks and the audit chain."""

import asyncio
import io
import json
import logging
import socket
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from cheema import Cheema, Depends, File, HTTPError, UploadFile
from cheema.audit import (
    AuditLog,
    JSONLinesAuditSink,
    MemoryAuditSink,
    SQLiteAuditSink,
    verify_audit_chain,
)
from cheema.logs import RedactingFilter, install_log_redaction
from cheema.outbound import OutboundBlocked, afetch, check_address, fetch
from cheema.production import SecurityPolicy
from cheema.testing import TestClient
from cheema.uploads import check_archive, check_upload, detect_type, safe_filename
from cheema.webhooks import sign_webhook, verify_webhook

CARD = "4111 1111 1111 1111"


# -- safe outbound HTTP -------------------------------------------------------------------------
class Local:
    def __init__(self, routes):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                Local.seen.append(dict(self.headers))  # before replying, so the client can't get ahead of it
                status, headers, body = routes.get(self.path, (404, {}, b"nope"))
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        Local.seen = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.5", "172.16.1.1", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0", "::1", "fe80::1", "::ffff:10.0.0.1", "fc00::1", "224.0.0.1"])
def test_check_address_refuses_internal_addresses(ip):
    with pytest.raises(OutboundBlocked):
        check_address(ip)


def test_check_address_allows_public_ones():
    check_address("93.184.216.34")
    check_address("2606:2800:220:1:248:1893:25c8:1946")


def test_fetch_refuses_local_servers_and_bad_urls():
    local = Local({"/": (200, {}, b"secret")})
    try:
        with pytest.raises(OutboundBlocked, match="private, local or reserved"):
            fetch(f"http://127.0.0.1:{local.port}/")
        with pytest.raises(OutboundBlocked, match="private, local or reserved"):
            fetch(f"http://localhost:{local.port}/")
        assert fetch(f"http://127.0.0.1:{local.port}/", allow_private=True).body == b"secret"
    finally:
        local.close()
    for url, reason in [("file:///etc/passwd", "scheme"), ("https://user:pw@example.com/", "user names"), ("http:///x", "no host"), ("http://a.example.com:99999/", "port")]:
        with pytest.raises(OutboundBlocked, match=reason):
            fetch(url)
    with pytest.raises(OutboundBlocked, match="isn't one the app may reach"):
        fetch("https://evil.test/", allowed_hosts=["api.example.com"])
    with pytest.raises(OutboundBlocked, match="scheme"):
        fetch("http://example.com/", schemes=("https",))


def test_dns_answers_with_any_private_address_are_refused(monkeypatch):
    def fake(host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)), (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    with pytest.raises(OutboundBlocked, match="10.0.0.1"):
        fetch("http://mixed.example/")


def test_redirects_are_checked_and_drop_credentials(monkeypatch):
    import cheema.outbound as outbound

    target = Local({"/final": (200, {}, b"done")})
    start = Local({"/": (302, {"location": f"http://localhost:{target.port}/final"}, b""), "/meta": (302, {"location": "http://169.254.169.254/latest/meta-data"}, b"")})

    def only_metadata_blocked(ip):
        if str(ip).startswith("169.254."):
            raise OutboundBlocked(f"the address {ip} is private, local or reserved")

    monkeypatch.setattr(outbound, "check_address", only_metadata_blocked)
    try:
        resp = fetch(f"http://127.0.0.1:{start.port}/", headers={"Authorization": "Bearer t", "X-Keep": "1"})
        assert resp.status == 200 and resp.body == b"done" and len(resp.redirects) == 1
        assert "Authorization" not in Local.seen[-1] and Local.seen[-1].get("X-Keep") == "1"
        with pytest.raises(OutboundBlocked, match="169.254.169.254"):
            fetch(f"http://127.0.0.1:{start.port}/meta")
        with pytest.raises(OutboundBlocked, match="redirects"):
            fetch(f"http://127.0.0.1:{start.port}/", max_redirects=0)
        big = Local({"/": (200, {}, b"x" * 100)})
        with pytest.raises(OutboundBlocked, match="larger"):
            fetch(f"http://127.0.0.1:{big.port}/", max_bytes=10)
        assert asyncio.run(afetch(f"http://127.0.0.1:{big.port}/")).text() == "x" * 100
        big.close()
    finally:
        start.close()
        target.close()


def test_a_redirect_from_https_to_http_drops_credentials(monkeypatch):
    import cheema.outbound as outbound

    target = Local({"/final": (200, {}, b"done")})
    start = Local({"/": (302, {"location": f"http://127.0.0.1:{target.port}/final"}, b"")})
    # There is no certificate here, so the "https" hop is a plain connection underneath.
    monkeypatch.setattr(outbound, "_PinnedHTTPSConnection", lambda host, ips, port, timeout, ctx: outbound._PinnedHTTPConnection(host, ips, port, timeout))
    sent = {"Authorization": "Bearer t", "Cookie": "s=1", "X-Keep": "1"}
    try:
        fetch(f"https://127.0.0.1:{start.port}/", headers=sent, allow_private=True)
        first, last = Local.seen[-2:]
        assert first["Authorization"] == "Bearer t" and first["Cookie"] == "s=1"
        assert "Authorization" not in last and "Cookie" not in last and last["X-Keep"] == "1"
        # Another port on the same host is another service.
        fetch(f"http://127.0.0.1:{start.port}/", headers=sent, allow_private=True)
        assert "Authorization" not in Local.seen[-1] and "Cookie" not in Local.seen[-1]
    finally:
        start.close()
        target.close()


@pytest.mark.parametrize(
    ("first", "then", "kept"),
    [
        ("https://a.example/", "/next", True),
        ("https://a.example/", "https://a.example:443/next", True),
        ("http://a.example/", "https://a.example/next", True),
        ("http://a.example:8080/", "https://a.example/next", False),
        ("http://a.example/", "https://a.example:8443/next", False),
        ("https://a.example/", "http://a.example/next", False),
        ("https://a.example/", "https://a.example:8443/next", False),
        ("https://a.example/", "https://b.example/next", False),
    ],
)
def test_which_redirects_keep_sign_in_headers(monkeypatch, first, then, kept):
    import cheema.outbound as outbound

    sent: list[dict] = []

    class Fake:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, verb, path, body=None, headers=None):
            sent.append(dict(headers))

        def getresponse(self):
            reply = type("Reply", (), {})()
            reply.status = 302 if len(sent) == 1 else 200
            reply.getheaders = lambda: [("location", then)] if len(sent) == 1 else []
            reply.read = lambda size=-1: b""
            return reply

        def close(self):
            pass

    monkeypatch.setattr(outbound, "_PinnedHTTPConnection", Fake)
    monkeypatch.setattr(outbound, "_PinnedHTTPSConnection", Fake)
    monkeypatch.setattr(outbound, "_resolve", lambda host, port, allow_private: ["93.184.216.34"])
    fetch(first, headers={"Authorization": "Bearer t"})
    assert ("Authorization" in sent[1]) is kept


# -- log and error-page redaction ---------------------------------------------------------------
def test_redacting_filter_cleans_messages_args_extras_and_tracebacks():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s %(token_field)s"))
    handler.addFilter(RedactingFilter())
    log = logging.getLogger("test.redaction")
    log.addHandler(handler)
    log.propagate = False
    try:
        try:
            raise ValueError("password=hunter2pass")
        except ValueError:
            log.exception("paying with %s using %s", CARD, "Bearer abcdefghijklmnopqrstuvwxyz", extra={"token_field": "ghp_" + "a" * 36})
    finally:
        log.removeHandler(handler)
    out = stream.getvalue()
    assert "4111" not in out and "abcdefghij" not in out and "ghp_" not in out and "hunter2" not in out
    assert out.count("[redacted]") >= 4


def test_install_log_redaction_and_the_app_switch(caplog):
    root = logging.getLogger()
    handler = logging.StreamHandler(io.StringIO())
    root.addHandler(handler)
    try:
        assert install_log_redaction() >= 1
        assert install_log_redaction() == 0  # not added twice
        assert any(isinstance(f, RedactingFilter) for f in handler.filters)
    finally:
        root.removeHandler(handler)
    app = Cheema(redact_secrets=True)

    @app.get("/pay")
    async def pay():
        raise HTTPError(400, f"card {CARD} declined", {"token": "sk_live_" + "a" * 24})

    plain = Cheema()
    plain.get("/pay")(pay)
    with TestClient(app) as c:
        body = c.get("/pay").json()
    assert "4111" not in json.dumps(body) and "sk_live" not in json.dumps(body)
    with TestClient(plain) as c:
        assert "4111" in c.get("/pay").json()["error"]  # unchanged unless you opt in


# -- webhooks -----------------------------------------------------------------------------------
SECRET = "whook-secret-0123456789abcdef"


def hook_app(**kwargs):
    app = Cheema()
    check = verify_webhook(kwargs.pop("secret", SECRET), **kwargs)

    @app.post("/hook")
    async def hook(body: bytes = Depends(check)):
        return {"got": json.loads(body)}

    return app, check


@pytest.mark.parametrize("scheme", ["hmac-sha256", "stripe", "github", "slack"])
def test_webhook_schemes_accept_good_signatures_and_refuse_replays(scheme):
    app, _ = hook_app(scheme=scheme)
    body = b'{"id": 1}'
    headers = sign_webhook(SECRET, body, scheme=scheme)
    with TestClient(app) as c:
        r = c.post("/hook", content=body, headers=headers)
        assert r.status_code == 200 and r.json() == {"got": {"id": 1}}
        assert c.post("/hook", content=body, headers=headers).status_code == 409
        assert c.post("/hook", content=b'{"id": 2}', headers=sign_webhook("wrong-secret", b'{"id": 2}', scheme=scheme, delivery_id="other")).status_code == 401
        assert c.post("/hook", content=body).status_code == 400


def test_standard_webhooks_and_rotation():
    import base64

    secret = "whsec_" + base64.b64encode(b"k" * 32).decode()
    old = "whsec_" + base64.b64encode(b"o" * 32).decode()
    app, _ = hook_app(scheme="standard", secret=[secret, old])
    body = b'{"id": 3}'
    with TestClient(app) as c:
        assert c.post("/hook", content=body, headers=sign_webhook(old, body, scheme="standard", delivery_id="m1")).status_code == 200
        assert c.post("/hook", content=body, headers=sign_webhook(secret, body, scheme="standard", delivery_id="m1")).status_code == 409
        assert c.post("/hook", content=body, headers=sign_webhook(secret, body, scheme="standard", delivery_id="m2")).status_code == 200


def test_webhook_timestamps_and_body_tampering():
    app, _ = hook_app(scheme="stripe", tolerance=60)
    body = b'{"id": 4}'
    with TestClient(app) as c:
        stale = sign_webhook(SECRET, body, scheme="stripe", timestamp=int(time.time()) - 3600)
        assert c.post("/hook", content=body, headers=stale).status_code == 401
        good = sign_webhook(SECRET, body, scheme="stripe")
        assert c.post("/hook", content=b'{"id": 5}', headers=good).status_code == 401


def test_webhook_shared_replay_cache_and_marks():
    from cheema import MemoryCache, auth_check  # noqa: F401

    cache = MemoryCache()
    app1, check = hook_app(replay_cache=cache)
    app2, _ = hook_app(replay_cache=cache)
    body = b'{"id": 6}'
    headers = sign_webhook(SECRET, body)
    with TestClient(app1) as a, TestClient(app2) as b:
        assert a.post("/hook", content=body, headers=headers).status_code == 200
        assert b.post("/hook", content=body, headers=headers).status_code == 409
    assert getattr(check, "__cheema_auth__", False)
    strict = Cheema(production=True, security=SecurityPolicy.strict(), docs_url=None, redoc_url=None, openapi_url=None)
    strict.post("/hook")(app1._routes[-1].handler)
    assert "route_without_auth" not in [f.code for f in strict.security_report()]
    with pytest.raises(ValueError):
        verify_webhook("", scheme="stripe")
    with pytest.raises(ValueError):
        verify_webhook(SECRET, scheme="nope")


# -- uploads ------------------------------------------------------------------------------------
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def zip_bytes(files, compression=zipfile.ZIP_DEFLATED):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


@pytest.mark.parametrize(
    "data, kind",
    [
        (PNG, "image/png"),
        (b"\xff\xd8\xff\xe0" + b"\x00" * 10, "image/jpeg"),
        (b"%PDF-1.7\n", "application/pdf"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp"),
        (b"<!DOCTYPE html><script>alert(1)</script>", "text/html"),
        (b'<?xml version="1.0"?><svg onload="x">', "image/svg+xml"),
        (b"name,total\nana,3\n", "text/plain"),
        (b"\x7fELF\x02\x01", "application/x-executable"),
        (b"MZ\x90\x00", "application/x-msdownload"),
        (zip_bytes({"a.txt": "hi"}), "application/zip"),
        (zip_bytes({"[Content_Types].xml": "<x/>", "word/document.xml": "<w/>"}), "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        (b"\x00\x01\x02\xff", "application/octet-stream"),
    ],
)
def test_detect_type(data, kind):
    assert detect_type(data) == kind


def test_check_archive_refuses_bombs_and_bad_paths():
    check_archive(zip_bytes({"a.txt": "hello", "b/c.txt": "world"}))
    for files, reason in [
        ({"../etc/passwd": "x"}, "leaves its folder"),
        ({"/abs.txt": "x"}, "leaves its folder"),
        ({"inner.zip": "x"}, "inside archives"),
        ({"bomb.txt": "0" * 5_000_000}, "compressed too much"),
    ]:
        with pytest.raises(HTTPError, match=reason):
            check_archive(zip_bytes(files))
    with pytest.raises(HTTPError, match="more than 3 files"):
        check_archive(zip_bytes({f"{i}.txt": "x" for i in range(4)}), max_files=3)
    with pytest.raises(HTTPError, match="more than 10 bytes"):
        check_archive(zip_bytes({"a.txt": "x" * 20}, zipfile.ZIP_STORED), max_total_size=10)
    with pytest.raises(HTTPError, match="can't be read"):
        check_archive(b"PK\x03\x04 not really")


def test_check_upload_in_a_route():
    app = Cheema()

    @app.post("/avatar")
    async def avatar(file: UploadFile = File()):
        kind = await check_upload(file, allowed=["image/*"], max_bytes=1000)
        return {"type": kind, "name": safe_filename(file.filename)}

    def form(data, name, content_type="image/png"):
        boundary = "xyz"
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\nContent-Type: {content_type}\r\n\r\n').encode() + data + f"\r\n--{boundary}--\r\n".encode()
        return {"content": body, "headers": {"content-type": f"multipart/form-data; boundary={boundary}"}}

    with TestClient(app) as c:
        r = c.post("/avatar", **form(PNG, "../../me.png"))
        assert r.status_code == 200 and r.json() == {"type": "image/png", "name": "me.png"}
        r = c.post("/avatar", **form(b"<html><script>x</script></html>", "photo.png"))
        assert r.status_code == 415 and r.json()["detail"]["type"] == "text/html"
        assert c.post("/avatar", **form(PNG + b"\x00" * 2000, "big.png")).status_code == 413


@pytest.mark.parametrize(
    "name, safe",
    [
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\me\\report.pdf", "report.pdf"),
        (".htaccess", "htaccess"),
        ("con.txt", "_con.txt"),
        ("my report (final).pdf", "my report _final_.pdf"),
        ("evil\x00name.png", "evilname.png"),
        ("", "file"),
        ("...", "file"),
        ("a" * 300 + ".txt", "a" * 116 + ".txt"),
    ],
)
def test_safe_filename(name, safe):
    assert safe_filename(name) == safe


# -- tamper-evident audit log -------------------------------------------------------------------
def test_audit_chain_finds_edits_gaps_and_reordering():
    log = AuditLog([MemoryAuditSink()], chain=True)
    for i in range(4):
        log.record("order.paid", actor="ana", target=f"order:{i}", details={"amount": i})
    assert log.verify() == []
    events = list(reversed(log.query(limit=10)))
    assert [e.details["_chain"]["seq"] for e in events] == [1, 2, 3, 4]
    edited = [e.as_dict() for e in events]
    edited[1]["details"]["amount"] = 999
    assert verify_audit_chain(edited) == ["event 2 (order.paid) was changed after it was recorded"]
    gap = [e.as_dict() for e in events]
    del gap[1]
    assert any("missing" in p for p in verify_audit_chain(gap))
    swapped = [events[0], events[2], events[1], events[3]]
    assert verify_audit_chain(swapped)
    assert "earlier events are missing" in verify_audit_chain(events[1:])[0]
    assert verify_audit_chain(events[1:], from_start=False) == []


def test_audit_chain_with_a_key_and_persistent_sinks(tmp_path):
    db = tmp_path / "audit.db"
    log = AuditLog([SQLiteAuditSink(db), JSONLinesAuditSink(tmp_path / "audit.jsonl")], chain_key="audit-key-" + "x" * 24)
    log.record("user.login", actor="ana")
    log.record("user.logout", actor="ana")
    assert log.verify() == []
    later = AuditLog([SQLiteAuditSink(db)], chain_key="audit-key-" + "x" * 24)  # a restart carries on
    later.record("user.login", actor="ben")
    assert later.verify() == []
    lines = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert verify_audit_chain(lines, key="audit-key-" + "x" * 24) == []
    assert verify_audit_chain(lines)  # without the key the hashes don't match
    plain = AuditLog([MemoryAuditSink()])
    assert "_chain" not in plain.record("x").details  # off unless you opt in


def test_audit_chain_over_a_jsonl_file_carries_on_after_a_restart(tmp_path):
    path = tmp_path / "audit.jsonl"
    first = AuditLog([JSONLinesAuditSink(path)], chain=True)
    first.record("a")
    first.record("b")
    second = AuditLog([JSONLinesAuditSink(path)], chain=True)
    second.record("c")
    assert second.verify() == []
    assert [e["details"]["_chain"]["seq"] for e in JSONLinesAuditSink(path).read()] == [1, 2, 3]
    assert AuditLog([], chain=True).verify()[0].startswith("no sink here")


def test_fetch_tries_each_checked_address(monkeypatch):
    local = Local({"/": (200, {}, b"ok")})

    real = socket.getaddrinfo

    def fake(host, port, *args, **kwargs):  # an address that refuses first, as when localhost is ::1 first
        if host == "dual.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.2", port)), (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    try:
        assert fetch(f"http://dual.example:{local.port}/", allow_private=True).body == b"ok"
    finally:
        local.close()
