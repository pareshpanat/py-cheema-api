"""fetch(): a limit on the whole call, its own threads, and one kind of error for a bad address."""
import asyncio
import contextvars
import http.client
import socket
import ssl
import threading
import time

import pytest

from cheema.outbound import OutboundBlocked, afetch, check_address, fetch


class Server:
    """Answers each connection with the given parts, waiting ``gap`` seconds after each."""

    def __init__(self, *parts, gap=0.0, repeat=1):
        self.parts, self.gap, self.repeat, self.asked = parts, gap, repeat, []
        self.closing = threading.Event()
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(50)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._answer, args=(conn,), daemon=True).start()

    def _answer(self, conn):
        with conn:
            try:
                self.asked.append(conn.recv(65536))
                for part in self.parts * self.repeat:
                    conn.sendall(part)
                    if self.gap and self.closing.wait(self.gap):
                        return
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closing.set()
        self.sock.close()


def timed(call):
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        call()
    assert time.monotonic() - started < 1.5


HEAD = b"HTTP/1.1 200 OK\r\ncontent-length: 1000\r\n\r\n"


def test_a_reply_that_trickles_in_ends_at_the_total_timeout():
    with Server(HEAD, *[b"x"] * 100, gap=0.05) as s:
        timed(lambda: fetch(s.url, timeout=5, total_timeout=0.4, allow_private=True))


def test_headers_that_trickle_in_end_at_the_total_timeout():
    for parts in ([b"HTTP/1.1 200 OK\r\n"] + [b"x-a: 1\r\n"] * 90, [b"HTTP/1.1 100 Continue\r\n\r\n"] * 90):
        with Server(*parts, gap=0.05) as s:
            timed(lambda: fetch(s.url, timeout=5, total_timeout=0.4, allow_private=True))


def test_redirects_share_the_total_timeout():
    with Server(b"HTTP/1.1 302 Found\r\nlocation: /again\r\ncontent-length: 0\r\n\r\n") as s:
        slow = s.parts
        s.parts = ()

        def answer(conn):
            with conn:
                conn.recv(65536)
                time.sleep(0.15)
                conn.sendall(slow[0])

        s._answer = answer
        timed(lambda: fetch(s.url, timeout=5, total_timeout=0.4, max_redirects=50, allow_private=True))


def test_a_slow_reply_within_the_limits_still_arrives():
    with Server(b"HTTP/1.1 200 OK\r\ncontent-length: 6\r\n\r\n", b"ab", b"cd", b"ef", gap=0.1) as s:
        reply = fetch(s.url, timeout=0.3, allow_private=True)
        assert reply.body == b"abcdef" and reply.status == 200
    with Server(b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n", b"2\r\nab\r\n", b"2\r\ncd\r\n0\r\n\r\n", gap=0.05) as s:
        assert fetch(s.url, allow_private=True).body == b"abcd"
    with Server(b"HTTP/1.0 200 OK\r\n\r\nuntil the end") as s:
        assert fetch(s.url, allow_private=True).body == b"until the end"


def test_the_wait_for_each_part_is_still_limited():
    with Server(HEAD, b"x", gap=3) as s, pytest.raises(TimeoutError):
        started = time.monotonic()
        try:
            fetch(s.url, timeout=0.2, allow_private=True)
        finally:
            assert time.monotonic() - started < 1.5


def test_a_large_body_is_sent_whole():
    got = []
    with Server() as s:
        def answer(conn):
            with conn:
                data = b""
                while len(data.partition(b"\r\n\r\n")[2]) < 300_000:
                    data += conn.recv(65536)
                got.append(data.partition(b"\r\n\r\n")[2])
                conn.sendall(b"HTTP/1.1 204 No Content\r\ncontent-length: 5\r\n\r\n")

        s._answer = answer
        assert fetch(s.url, method="post", body=b"ab" * 150_000, allow_private=True).status == 204
    assert got == [b"ab" * 150_000]


@pytest.mark.parametrize("url", ["http://[::1", "http://a..b/", f"http://{'a' * 64}.example/", "http://a\x00b/", "http://h:99999/"])
def test_an_address_that_cannot_be_used_is_blocked(url):
    with pytest.raises(OutboundBlocked):
        fetch(url)
    with Server(b"HTTP/1.1 302 Found\r\nlocation: " + url.replace("\x00", " ").encode() + b"\r\ncontent-length: 0\r\n\r\n") as s:
        with pytest.raises(OutboundBlocked):
            fetch(s.url, allow_private=True)


def test_other_characters_in_the_path_are_encoded():
    with Server(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\nok") as s:
        fetch(s.url + "/caf\u00e9 au/%20lait?q=\u00fc&a=b c", allow_private=True)
        assert s.asked[0].startswith(b"GET /caf%C3%A9%20au/%20lait?q=%C3%BC&a=b%20c HTTP/1.1\r\n")
        with Server("HTTP/1.1 302 Found\r\nlocation: {}/caf\u00e9\r\ncontent-length: 0\r\n\r\n".format(s.url).encode()) as first:
            fetch(first.url, allow_private=True)
        assert s.asked[1].startswith(b"GET /caf%C3%A9 HTTP/1.1\r\n")


def test_a_reply_that_is_cut_short_is_an_error():
    for reply in (HEAD + b"five!", b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\nff\r\nfive!"):
        with Server(reply) as s:
            with pytest.raises(OutboundBlocked, match="too early") as caught:
                fetch(s.url, allow_private=True)
            assert isinstance(caught.value, http.client.IncompleteRead)
    with Server(HEAD) as s:  # no body belongs to a HEAD request
        assert fetch(s.url, method="HEAD", allow_private=True).body == b""


def test_site_local_addresses_are_private():
    with pytest.raises(OutboundBlocked):
        check_address("fec0::1")
    check_address("2606:4700::1111")


def test_afetch_leaves_the_shared_threads_alone():
    value = contextvars.ContextVar("value", default="")

    async def main():
        value.set("kept")
        loop = asyncio.get_running_loop()
        with Server(HEAD, gap=5) as s:
            slow = [asyncio.ensure_future(afetch(s.url, timeout=5, total_timeout=0.6, allow_private=True)) for _ in range(40)]
            await asyncio.sleep(0.1)
            started = time.monotonic()
            await asyncio.to_thread(lambda: None)
            assert time.monotonic() - started < 0.3
            assert loop._default_executor is not None and len(loop._default_executor._threads) == 1
            done = await asyncio.gather(*slow, return_exceptions=True)
            assert all(isinstance(e, TimeoutError) for e in done)
        with Server(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\nok") as s:
            assert (await afetch(s.url, allow_private=True)).text() == "ok"

    asyncio.run(main())


def test_https_still_checks_the_name_on_the_certificate(tmp_path):
    import datetime

    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
    except ImportError:
        pytest.skip("needs cryptography")

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.oid.NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(1)
        .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False).sign(key, hashes.SHA256())
    )
    pem = tmp_path / "cert.pem"
    pem.write_bytes(
        cert.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    served = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    served.load_cert_chain(pem)
    body = b"y" * 200_000
    with Server() as s:
        def answer(conn):
            try:
                with served.wrap_socket(conn, server_side=True) as tls:
                    s.asked.append(tls.recv(65536))
                    tls.sendall(b"HTTP/1.1 200 OK\r\ncontent-length: 200000\r\n\r\n" + body)
            except OSError:
                pass

        s._answer = answer
        port = s.url.rpartition(":")[2]
        trusting = ssl.create_default_context(cafile=str(pem))
        assert fetch(f"https://localhost:{port}/", allow_private=True, context=trusting).body == body
        assert f"Host: localhost:{port}\r\n".encode() in s.asked[0]
        with pytest.raises(OutboundBlocked, match="certificate"):
            fetch(f"https://127.0.0.1:{port}/", allow_private=True, context=trusting)
        with pytest.raises(OutboundBlocked, match="certificate"):
            fetch(f"https://localhost:{port}/", allow_private=True)
