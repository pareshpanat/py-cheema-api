"""Requests, files, sessions, caching and WebSockets on a real server, with clients that leave, stall or send odd things."""
from __future__ import annotations

import http.client
import importlib.util
import os
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from tools.release_check.common import (
    ROOT,
    Reply,
    Server,
    Skip,
    WebSocketClient,
    need,
    open_stream,
    read_until,
    start_server,
    stop,
    wait_until,
)

NO_WEBSOCKETS = "" if importlib.util.find_spec("websockets") or importlib.util.find_spec("wsproto") else "uvicorn needs the package websockets for WebSockets"


def seconds(call: Callable[[], Any]) -> float:
    started = time.monotonic()
    call()
    return time.monotonic() - started


def raw(server: Server, lines: str, body: bytes = b"") -> Reply:
    """Send a request as written, header lines given twice included, and read the answer to its end."""
    with socket.create_connection(("127.0.0.1", server.port), timeout=10) as sock:
        sock.sendall(lines.strip().replace("\n", "\r\n").encode("utf-8") + b"\r\nconnection: close\r\n\r\n" + body)
        response = http.client.HTTPResponse(sock)
        response.begin()
        return Reply(response.status, response.getheaders(), response.read())


def check_root_path() -> None:
    """Routes, mounted apps, docs, redirects and WebSockets answer behind --root-path"""
    source = """
        from cheema import Cheema, HTTPSRedirectMiddleware, Request, WebSocket

        app, child = Cheema(), Cheema()

        @app.get("/items")
        async def items(req: Request):
            return [req.path, req.url_path_for("items")]

        @app.get("/slash/")
        async def slash():
            return 1

        @app.websocket("/ws")
        async def ws(socket: WebSocket):
            await socket.accept()
            await socket.send_text(socket.path)
            await socket.close()

        @child.get("/items")
        async def child_items(req: Request):
            return req.path

        app.mount("/child", child)
        secure = Cheema()
        secure.use_asgi(HTTPSRedirectMiddleware())
        app.mount_host("secure.test", secure)
    """
    for command in ("uvicorn", "cheema"):
        with start_server(source, command=command, root_path="/api") as server:  # the proxy has taken /api off
            assert server.request("/items").json() == ["/items", "/api/items"]
            assert server.request("/child/items").text == "/items"
            assert server.request("/slash").headers["location"] == "/api/slash/"
            docs = server.request("/docs")
            assert docs.status == 200 and "/api/openapi.json" in docs.text
            assert "/items" in server.request("/openapi.json").json()["paths"]
            assert server.request("/nope").status == 404
            redirect = raw(server, "GET /x HTTP/1.1\nhost: secure.test")
            assert redirect.headers["location"] == "https://secure.test/api/x"
            if not NO_WEBSOCKETS:
                with WebSocketClient(server.url + "/ws") as ws:
                    assert ws.receive() == "/ws"
    if NO_WEBSOCKETS:
        raise Skip("the rest passed; " + NO_WEBSOCKETS)


def check_long_path() -> None:
    """A long path on a route with several parameters in one segment takes no time"""
    source = """
        from cheema import Cheema

        app = Cheema()

        @app.get("/reports/{year}-{month}-{day}.csv")
        async def report(year, month, day):
            return [year, month, day]

        @app.get("/files/{a}-{b}.txt")
        async def file(a, b):
            return [a, b]
    """
    with start_server(source) as server:
        assert server.request("/reports/2026-01-02.csv").json() == ["2026", "01", "02"]
        for path in ("/reports/" + "-" * 3000, "/files/" + "-" * 30_000):
            assert seconds(lambda path=path: server.request(path)) < 1, path[:20]


def check_streams_whose_clients_left() -> None:
    """With default settings, 250 clients that leave endless streams don't keep others waiting"""
    source = """
        import asyncio

        from cheema import Cheema, EventSourceResponse, Request, StreamingResponse

        app, child = Cheema(), Cheema()
        running = 0

        async def endless(item, wait):
            global running
            running += 1
            try:
                while True:
                    yield item
                    await asyncio.sleep(wait)
            finally:
                running -= 1

        def plain():
            while True:
                yield "x" * 100

        @app.get("/running")
        async def count():
            return running

        @app.get("/events")
        async def events():
            return EventSourceResponse(endless({"data": "x"}, 0.1))

        @app.get("/stream")
        async def stream():
            return StreamingResponse(endless("x", 0.1))

        @app.get("/never-waits")
        async def never_waits():
            return StreamingResponse(endless("x", 0))

        @app.get("/plain")
        async def plain_generator():
            return StreamingResponse(plain())

        @app.get("/handler")
        async def handler():
            while True:
                yield {"n": 1}
                await asyncio.sleep(0.1)

        @app.post("/unread")
        async def unread(req: Request):
            return StreamingResponse(endless("x", 0.1))

        child.get("/stream")(stream)
        child.get("/running")(count)
        app.mount("/child", child)
    """
    with start_server(source) as server:
        for path in ("/events", "/stream", "/never-waits", "/plain", "/handler", "/unread", "/child/stream"):
            method, body = ("POST", b"z" * 5000) if path == "/unread" else ("GET", b"")
            socks = [open_stream(server.url + path, method, body=body) for _ in range(250)]
            time.sleep(0.5)
            for sock in socks:
                sock.close()
            time.sleep(1)
            for count in ("/running", "/child/running"):
                took = seconds(lambda url=count: server.request(url))
                assert took < 1, f"{path}: another request took {took:.1f} seconds"
        assert int(server.request("/running").text) <= 400  # 200 of each app, the oldest stopped first


def check_big_files() -> None:
    """HEAD of a big file, or a client that leaves in the middle of it, holds up nobody else"""
    source = """
        from cheema import Cheema

        app = Cheema()
        app.mount_static("/files", "files")

        @app.get("/ping")
        async def ping():
            return 1
    """
    with start_server(source, files={"files/small.txt": "0123456789"}) as server:
        size = 4 * 1024**3
        with open(server.directory / "files" / "big.bin", "wb") as f:
            f.truncate(size)  # takes no space
        slowest = 0.0
        for method in ("HEAD", "GET"):
            sock = open_stream(server.url + "/files/big.bin", method)
            assert str(size).encode() in read_until(sock, b"\r\n\r\n")
            if method == "GET":
                sock.close()
            for _ in range(20):
                slowest = max(slowest, seconds(lambda: server.request("/ping")))
            sock.close()
        assert slowest < 0.5, f"/ping took {slowest:.2f} seconds"
        part = server.request("/files/small.txt", headers={"range": "bytes=4-"})
        assert (part.status, part.text) == (206, "456789")
        changed = server.request("/files/small.txt", headers={"range": "bytes=4-", "if-range": '"another"'})
        assert (changed.status, changed.text) == (200, "0123456789")


def check_plain_generator() -> None:
    """A handler that yields and waits leaves the server free for other requests"""
    source = """
        import time
        from cheema import Cheema

        app = Cheema()

        @app.get("/rows")
        def rows():
            for n in range(3):
                time.sleep(0.4)
                yield {"n": n}

        @app.get("/ping")
        async def ping():
            return 1
    """
    with start_server(source) as server, ThreadPoolExecutor(1) as pool:
        running = pool.submit(server.request, "/rows")
        time.sleep(0.1)
        assert max(seconds(lambda: server.request("/ping")) for _ in range(5)) < 0.3
        assert running.result().text == '{"n":0}\n{"n":1}\n{"n":2}\n'


def check_errors_and_shutdown() -> None:
    """Errors in handlers, in exception handlers and over WebSockets are answered and logged, and the server still stops at once"""
    source = """
        from cheema import Body, Cheema, HTTPError, WebSocket

        app = Cheema(shutdown_drain_timeout=15, log_format="json")

        @app.exception_handler(KeyError)
        async def missing(req, exc):
            raise HTTPError(404, "not here")

        @app.exception_handler(LookupError)
        async def broken(req, exc):
            raise RuntimeError("the handler broke")

        @app.get("/key")
        async def key():
            raise KeyError("k")

        @app.get("/lookup")
        async def lookup():
            raise LookupError("l")

        @app.post("/name")
        async def name(name: str = Body(max_length=1)):
            return name

        @app.websocket("/ws")
        async def ws(socket: WebSocket):
            await socket.accept()
            raise ValueError("socket trouble")
    """
    with start_server(source) as server:
        missing, broken = server.request("/key"), server.request("/lookup")
        assert (missing.status, missing.json()["error"], broken.status) == (404, "not here", 500)
        assert broken.json()["error"] == "Internal Server Error"
        odd = server.request("/name", "POST", body=b'"\\ud800\\ud800"', headers={"content-type": "application/json"})
        assert odd.status == 422 and odd.json()["detail"]["errors"]
        if not NO_WEBSOCKETS:
            with WebSocketClient(server.url + "/ws") as ws:
                assert ws.receive() == 1011
            wait_until(lambda: "socket trouble" in server.errors + server.output, 5, "the error of the WebSocket in the log")
        assert "the handler broke" in server.errors + server.output
        assert seconds(lambda: stop(server.process, 20)) < 5  # nothing is counted as still running
    if NO_WEBSOCKETS:
        raise Skip("the rest passed; " + NO_WEBSOCKETS)


def check_failed_start() -> None:
    """A start that fails shows its own error, and what was opened is closed"""
    source = """
        from cheema import Cheema

        app, child = Cheema(), Cheema()
        app.startup(lambda: print("opened"))
        app.shutdown(lambda: print("closed"))

        def connect():
            print("connecting")
            raise ValueError("no such database server")

        child.add_state_resource("db", connect)
        app.mount("/child", child)
    """
    try:
        with start_server(source):
            raise AssertionError("the server started")
    except RuntimeError as exc:
        assert "no such database server" in str(exc), str(exc)
        assert "positional argument" not in str(exc)


def check_odd_addresses_and_headers() -> None:
    """Redirects, headers, cookies and file names with other letters, numbers and quotes reach the client whole"""
    source = """
        from cheema import Cheema, CSVResponse, FileResponse, HTTPError, JSONResponse, RedirectResponse, Response

        app = Cheema()
        app.get("/\\u65e5\\u672c/", name="a")(lambda: 1)
        app.get("/a b/", name="b")(lambda: 1)
        app.get("/pairs")(lambda: JSONResponse({}, headers=[("x-a", "1")]))
        app.get("/dict")(lambda: JSONResponse({}, headers={"x-a": 1}))

        @app.get("/go")
        async def go(to: str):
            return RedirectResponse(to)

        @app.get("/number")
        async def number(response: Response):
            response.headers["x-a"] = 1
            return []

        @app.get("/file")
        async def file(name: str):
            reply = FileResponse("main.py", filename=name, headers={"x-a": "1"})
            reply.set_cookie("one", "1")
            reply.set_cookie("two", "2")
            return reply

        @app.get("/csv")
        async def csv(name: str):
            return CSVResponse([(1,)], filename=name)

        @app.get("/refused")
        async def refused():
            raise HTTPError(401, "No", headers=[("www-authenticate", "Bearer"), ("www-authenticate", "Basic")])
    """
    with start_server(source) as server:
        places = {"/%E6%97%A5%E6%9C%AC": "/%E6%97%A5%E6%9C%AC/", "/a%20b": "/a%20b/", "/go?to=/%E6%97%A5": "/%E6%97%A5", "/go?to=/caf%C3%A9%20x": "/caf%C3%A9%20x"}
        for path, location in places.items():
            reply = server.request(path)
            assert (reply.status, reply.headers["location"]) == (307, location), path
        for path in ("/pairs", "/dict", "/number", "/file?name=a.txt"):
            reply = server.request(path)
            assert (reply.status, reply.headers.get("x-a")) == (200, "1"), path
        file = server.request("/file?name=a%22%3B%20filename%3D%22b.exe")
        assert sum(k == "set-cookie" for k, _ in file.header_list) == 2
        assert '; filename="b.exe' not in file.headers["content-disposition"]
        for path in ("/file", "/csv"):
            assert "filename*=UTF-8''%E6%97%A5.csv" in server.request(path + "?name=%E6%97%A5.csv").headers["content-disposition"]
            assert server.request(path + "?name=a%0Ab.csv").status < 600  # answered, whichever way
        assert [v for k, v in server.request("/refused").header_list if k == "www-authenticate"] == ["Bearer", "Basic"]


def check_sessions() -> None:
    """Signing in and out works inside a mounted app, with cookies on several lines, and a slow request doesn't undo it"""
    source = """
        import asyncio
        from cheema import Cheema, MemorySessionBackend, Request, SessionMiddleware

        app, child = Cheema(), Cheema()
        app.use_asgi(SessionMiddleware("k" * 40, backend=MemorySessionBackend()))

        @child.post("/login")
        async def login(req: Request):
            req.rotate_session()
            req.set_session_value("user", "ada")

        @child.post("/logout")
        async def logout(req: Request):
            req.clear_session()

        @child.post("/slow")
        async def slow(req: Request):
            await asyncio.sleep(0.6)
            req.set_session_value("seen", 1)

        @child.get("/me")
        async def me(req: Request):
            return [req.session.get("user"), sorted(req.cookies)]

        app.mount("/account", child)
    """
    with start_server(source) as server, ThreadPoolExecutor(1) as pool:
        cookie = server.request("/account/login", "POST").headers["set-cookie"].split(";")[0]
        name = cookie.partition("=")[0]
        assert raw(server, f"GET /account/me HTTP/1.1\nhost: x\ncookie: {cookie}\ncookie: theme=dark").json() == ["ada", sorted([name, "theme"])]
        late = pool.submit(server.request, "/account/slow", "POST", headers={"cookie": cookie})
        time.sleep(0.2)
        assert "Max-Age=0" in server.request("/account/logout", "POST", headers={"cookie": cookie}).headers["set-cookie"]
        late.result()
        assert server.request("/account/me", headers={"cookie": cookie}).json()[0] is None


def check_one_connection_several_users() -> None:
    """Requests that share a connection don't share their user"""
    source = """
        from cheema import AuditLog, Cheema, Depends, MemoryAuditSink, Request, current_principal, require_roles

        app = Cheema()
        app.use_audit(AuditLog([MemoryAuditSink()]))

        def user(req: Request):
            name = req.headers.get("x-user")
            return {"sub": name, "roles": ["staff"]} if name else None

        staff = Depends(require_roles("staff", user=user))

        @app.post("/upload", dependencies=[staff])
        async def upload(body: bytes = b""):
            return len(body)

        @app.get("/staff", dependencies=[staff])
        async def see():
            return current_principal()["sub"]

        @app.get("/open")
        async def anyone():
            return {"actor": app.audit("seen").actor, "user": current_principal()}
    """
    size = 900_000
    upload = f"POST /upload HTTP/1.1\r\nhost: x\r\nx-user: ann\r\ncontent-type: application/octet-stream\r\ncontent-length: {size}\r\n\r\n".encode() + b"x" * size
    staff = b"GET /staff HTTP/1.1\r\nhost: x\r\nx-user: ann\r\n\r\n"
    with start_server(source) as server:
        for first in (upload, staff):
            with socket.create_connection(("127.0.0.1", server.port), timeout=10) as sock:
                sock.sendall(first + b"GET /open HTTP/1.1\r\nhost: x\r\n\r\n")
                got = read_until(sock, b'"user":null')
                assert b'"actor":null' in got, got


def check_cached_replies() -> None:
    """A cached route tells apart tenants, hosts and visitors, however the request is written"""
    source = """
        import itertools
        from cheema import Cheema, Depends, Header, HTTPError, MemoryCache, Request, RouteCache, SessionMiddleware

        app, child = Cheema(cache=MemoryCache()), Cheema(cache=MemoryCache())
        child.use_asgi(SessionMiddleware("k" * 40))
        app.mount("/me", child)
        members, visits = {"key-a": "acme", "key-b": "other"}, itertools.count()

        def tenant(x_tenant: str = Header(), x_user_key: str = Header()):
            if members.get(x_user_key) != x_tenant:
                raise HTTPError(403, "not your tenant")
            return x_tenant

        @app.get("/invoices", cache=RouteCache(vary=("x-tenant",)))
        async def invoices(t=Depends(tenant)):
            return t

        @app.get("/shop/{slug}", cache=60)
        async def product(slug: str):
            return {"product": slug}

        @app.get("/{slug}", cache=60)
        async def page(slug: str):
            return {"page": slug}

        @child.get("/visit", cache=60)
        async def visit(req: Request):
            req.set_session_value("visitor", number := next(visits))
            return number
    """
    with start_server(source) as server:
        assert server.request("/invoices", headers={"x-tenant": "acme", "x-user-key": "key-a"}).text == "acme"
        twice = raw(server, "GET /invoices HTTP/1.1\nhost: x\nx-tenant: acme\nx-tenant: other\nx-user-key: key-b")
        assert (twice.status, twice.text) == (200, "other")
        raw(server, "GET /shoes HTTP/1.1\nhost: e.com/shop")
        assert raw(server, "GET /shop/shoes HTTP/1.1\nhost: e.com").json() == {"product": "shoes"}
        replies = [server.request("/me/visit") for _ in range(2)]
        assert replies[0].text != replies[1].text and all("set-cookie" in r.headers for r in replies)


def check_background_tasks() -> None:
    """A reply that is compressed or cached goes out before its background tasks, and a failing task doesn't change it"""
    source = """
        import asyncio
        from cheema import BackgroundTasks, Cheema, CompressionMiddleware, GZipMiddleware, ResponseCacheMiddleware

        app = Cheema()
        for name, middleware in (("gzip", GZipMiddleware), ("compress", CompressionMiddleware), ("cache", ResponseCacheMiddleware)):
            child = Cheema()
            child.use_asgi(middleware())

            @child.get("/slow")
            async def slow(tasks: BackgroundTasks):
                tasks.add_task(asyncio.sleep, 1.5)
                return "x" * 2000

            @child.get("/fails")
            async def fails(tasks: BackgroundTasks):
                tasks.add_task({}.pop, "nothing")
                return "x" * 2000

            app.mount("/" + name, child)
    """
    with start_server(source) as server:
        for name in ("gzip", "compress", "cache"):
            with open_stream(f"{server.url}/{name}/slow", headers={"accept-encoding": "gzip"}) as sock:
                assert seconds(lambda sock=sock: read_until(sock, b"200 OK")) < 1, name
            assert server.request(f"/{name}/fails", headers={"accept-encoding": "gzip"}).status == 200, name


def check_broadcast_to_a_stalled_client() -> None:
    """A WebSocket client that stops reading doesn't hold messages back from the others"""
    if NO_WEBSOCKETS:
        raise Skip(NO_WEBSOCKETS)
    source = """
        from cheema import Cheema, ConnectionManager, WebSocket

        app, room = Cheema(), ConnectionManager()

        @app.websocket("/room")
        async def join(ws: WebSocket):
            await room.connect(ws)
            try:
                while True:
                    await ws.receive_text()
            except RuntimeError:
                pass
            finally:
                room.remove(ws)

        @app.post("/say")
        async def say():
            await room.broadcast_text("z" * 900_000)
    """
    with start_server(source) as server, WebSocketClient(server.url + "/room") as stalled, WebSocketClient(server.url + "/room") as client:
        assert stalled.status == client.status == 101
        with ThreadPoolExecutor(1) as pool:
            for _ in range(12):
                said = pool.submit(server.request, "/say", "POST")
                assert len(client.receive()) == 900_000
                assert said.result().status == 200


def check_websocket_subprotocol() -> None:
    """The agreed sub-protocol is sent back as the client wrote it"""
    if NO_WEBSOCKETS:
        raise Skip(NO_WEBSOCKETS)
    source = """
        from cheema import Cheema, WebSocket

        app = Cheema()

        @app.websocket("/ws")
        async def ws(socket: WebSocket):
            await socket.accept_subprotocol(["Chat.v1"])
            await socket.receive()
    """
    upgrade = {"upgrade": "websocket", "connection": "Upgrade", "sec-websocket-key": "A" * 22 + "==", "sec-websocket-version": "13"}
    with start_server(source) as server, open_stream(server.url + "/ws", headers={**upgrade, "sec-websocket-protocol": "chat.v1"}) as sock:
        head = read_until(sock, b"\r\n\r\n")
        assert b" 101 " in head and b"chat.v1\r\n" in head, head


def check_uploads() -> None:
    """Multipart bodies are limited outside their files too, and uploaded files are closed when the request ends"""
    source = """
        import gc, os
        from cheema import Cheema, File, UploadFile

        app = Cheema(max_body_bytes=60_000_000, multipart_max_part_size=2_000_000, multipart_max_file_size=2_000_000)
        gc.disable()

        @app.post("/up")
        async def up(f: UploadFile = File()):
            return f.size

        @app.get("/open")
        async def count():
            return len(os.listdir("/proc/self/fd"))
    """
    form = {"content-type": "multipart/form-data; boundary=X"}
    with start_server(source) as server:
        with open_stream(server.url + "/up", "POST", headers={**form, "content-length": "50000000"}) as sock:
            sock.sendall(b"--X\r\nA: " + b"x" * 3_000_000)
            assert b" 413 " in read_until(sock, b"\r\n\r\n")
        if not os.path.isdir("/proc/self/fd"):
            raise Skip("needs /proc to count open files")
        before = server.request("/open").json()
        body = b'--X\r\nContent-Disposition: form-data; name="f"; filename="a;b"\r\n\r\n' + b"x" * 1_500_000 + b"\r\n--X--\r\n"
        for _ in range(20):
            assert server.request("/up", "POST", headers=form, body=body).json() == 1_500_000
        wait_until(lambda: server.request("/open").json() < before + 5, 5, "the uploaded files to be closed")


def check_sign_in_keys_while_the_provider_is_down() -> None:
    """Known signing keys go on working while their server is slow or down, and other routes aren't held up"""
    need("jwt", "cryptography")
    source = """
        import http.server, json, threading, time
        import jwt
        from cryptography.hazmat.primitives.asymmetric import ec
        from cheema import Cheema, Depends, JWKSCache, jwt_auth

        key = ec.generate_private_key(ec.SECP256R1())
        public = {**json.loads(jwt.algorithms.ECAlgorithm.to_jwk(key.public_key())), "kid": "a"}
        now = {"mode": "ok", "calls": 0}

        class Provider(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                now["calls"] += 1
                if now["mode"] == "slow":
                    time.sleep(3)
                body = json.dumps({"keys": [public]}).encode()
                self.send_response(503 if now["mode"] == "down" else 200)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        provider = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        threading.Thread(target=provider.serve_forever, daemon=True).start()
        app = Cheema()
        signed_in = jwt_auth(jwks_url=f"http://127.0.0.1:{provider.server_port}/keys", jwks_cache=JWKSCache(ttl_seconds=0.5))
        app.get("/me", dependencies=[Depends(signed_in)])(lambda: 1)
        app.get("/plain")(lambda: 1)

        @app.get("/token")
        async def token():
            return jwt.encode({"exp": time.time() + 600}, key, algorithm="ES256", headers={"kid": "a"})

        @app.post("/provider/{mode}")
        async def provider_mode(mode: str):
            now.update(mode=mode, calls=0)

        @app.get("/calls")
        async def calls():
            return now["calls"]
    """
    with start_server(source) as server:
        me = {"authorization": "Bearer " + server.request("/token").text}
        assert server.request("/me", headers=me).status == 200
        server.request("/provider/down", "POST")
        time.sleep(0.6)  # the keys have expired
        assert [server.request("/me", headers=me).status for _ in range(6)] == [200] * 6
        assert server.request("/calls").json() <= 1
        server.request("/provider/slow", "POST")
        with ThreadPoolExecutor(40) as pool:
            waiting = [pool.submit(server.request, "/me", headers=me) for _ in range(39)]
            time.sleep(0.3)
            assert seconds(lambda: server.request("/plain")) < 1
            assert {w.result().status for w in waiting} == {200}


def check_calls_to_slow_sites() -> None:
    """A call to a site that answers byte by byte ends in time and takes no thread from the app"""
    source = """
        import socket, threading, time
        from cheema import Cheema
        from cheema.outbound import afetch

        listener = socket.create_server(("127.0.0.1", 0), backlog=100)

        def trickle(connection):
            try:
                connection.recv(65536)
                connection.sendall(b"HTTP/1.1 200 OK\\r\\ncontent-length: 100000\\r\\n\\r\\n")
                while True:
                    connection.sendall(b"x")
                    time.sleep(0.2)
            except OSError:
                pass

        def accept():
            while True:
                threading.Thread(target=trickle, args=(listener.accept()[0],), daemon=True).start()

        threading.Thread(target=accept, daemon=True).start()
        app = Cheema()

        @app.get("/preview")
        async def preview():
            started = time.monotonic()
            try:
                await afetch(f"http://127.0.0.1:{listener.getsockname()[1]}/", timeout=1, total_timeout=2, allow_private=True)
            except Exception as exc:
                return [type(exc).__name__, time.monotonic() - started]

        app.get("/plain")(lambda: 1)
    """
    with start_server(source) as server, ThreadPoolExecutor(20) as pool:
        calls = [pool.submit(server.request, "/preview") for _ in range(20)]
        time.sleep(0.4)
        assert seconds(lambda: server.request("/plain")) < 1
        for call in calls:
            error, took = call.result().json()
            assert error == "TimeoutError" and took < 8, (error, took)
        assert seconds(lambda: server.request("/preview")) < 3


def check_audit_log_with_several_workers() -> None:
    """Workers and threads that record at the same time keep one unbroken audit chain"""
    source = """
        import os
        from cheema import AuditLog, Cheema, SQLiteAuditSink

        app = Cheema()
        app.use_audit(AuditLog([SQLiteAuditSink("audit.db")], chain_key="k"))

        @app.post("/pay")
        def pay():
            app.audit("paid")
            return os.getpid()
    """
    with start_server(source, workers=2) as server:
        with ThreadPoolExecutor(16) as pool:
            workers = {pool.submit(server.request, "/pay", "POST") for _ in range(200)}
            assert {w.result().status for w in workers} == {200}
        sys.path.insert(0, str(ROOT))
        from cheema import AuditLog, SQLiteAuditSink

        sink = SQLiteAuditSink(server.directory / "audit.db")
        assert AuditLog([sink], chain_key="k").verify() == []
        assert len(sink.query(limit=1000)) == 200
        sink.close()


def check_retry_guidance() -> None:
    """Retry hints stay with their own request and change no status, under load and with clients leaving"""
    source = """
    from cheema import Cheema, HTTPError, Model, Query, Security, field, oauth2_bearer

    class Item(Model):
        quantity: int = field(ge=1, le=9)
        note: str = field(max_len=5)

    user = oauth2_bearer("/token", secret="k" * 40)
    app = Cheema(self_healing_errors=True, validate_annotated=True, redact_secrets=True)

    @app.post("/items")
    async def items(data: Item):
        return {"ok": True}

    @app.get("/list")
    def listing(size: int = Query(ge=1, le=50)):
        return {"size": size}

    @app.get("/admin")
    async def admin(me=Security(user, scopes=["admin"])):
        return {"ok": True}

    @app.get("/own")
    async def own():
        raise HTTPError(409, "Busy", retry_guidance=[{"location": ["own"], "action": "wait", "hint": "Try later."}])

    @app.exception_handler(ZeroDivisionError)
    async def handled(request, exc):
        raise HTTPError(422, "Validation Error", {"errors": []})

    @app.get("/broken")
    async def broken():
        return 1 / 0
    """
    good = {"quantity": 2, "note": "ok"}
    cases = [
        ("POST", "/items", good, 200, None),
        ("POST", "/items", {"quantity": 0, "note": "ok"}, 422, [["body", "quantity"]]),
        ("POST", "/items", {"quantity": 2, "note": "far too long"}, 422, [["body", "note"]]),
        ("POST", "/items", {"note": "ok"}, 422, [["body", "quantity"]]),
        ("GET", "/list?size=7", None, 200, None),
        ("GET", "/list?size=99", None, 422, [["query", "size"]]),
        ("GET", "/list", None, 422, [["query", "size"]]),
        ("GET", "/admin", None, 401, [["header", "authorization"]]),
        ("GET", "/own", None, 409, [["own"]]),
        ("GET", "/broken", None, 422, None),
    ]

    def one(server: Server, number: int) -> None:
        method, path, body, status, where = cases[number % len(cases)]
        if number % 13 == 0:  # a client that sends and leaves
            open_stream(server.url + path, method, headers={"content-type": "application/json"}, body=b'{"quantity": 0}').close()
            return
        reply = server.request(path, method, json=body)
        assert reply.status == status, (path, body, reply.status, reply.body)
        answer = reply.json()
        hints = answer.get("retry_guidance") or (answer.get("detail") or {}).get("retry_guidance") if isinstance(answer, dict) else None
        got = [h["location"] for h in hints] if hints else None
        assert got == where, (path, body, answer)

    with start_server(source) as server:
        with ThreadPoolExecutor(max_workers=100) as pool:
            list(pool.map(lambda n: one(server, n), range(4000)))
        assert server.request("/list?size=1").status == 200
        assert "Traceback" not in server.errors, server.errors[-3000:]
