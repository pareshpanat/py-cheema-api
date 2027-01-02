"""``FileResponse``: big files, ranges, resumed downloads and repeated headers."""
import asyncio
import os

import pytest

from cheema import Cheema, FileResponse, TestClient


@pytest.fixture
def file(tmp_path):
    path = tmp_path / "a.bin"
    path.write_bytes(b"0123456789")
    return path


def client(make):
    app = Cheema()
    app.get("/f")(make)
    return TestClient(app)


def send(response, method="GET", headers=None):
    """The messages a server would get, and how often another task had its turn meanwhile."""
    turns = 0

    async def main():
        nonlocal turns
        messages = []

        async def other():
            nonlocal turns
            while True:
                turns += 1
                await asyncio.sleep(0)

        async def take(message):
            messages.append(message)

        response.prepare_for_request(headers or {}, method=method)
        task = asyncio.ensure_future(other())
        await response.send(take)
        task.cancel()
        return messages

    return asyncio.run(main()), turns


def test_others_get_a_turn_while_a_file_is_sent(file):
    messages, turns = send(FileResponse(str(file), chunk_size=1))
    assert b"".join(m.get("body", b"") for m in messages) == b"0123456789"
    assert [m["more_body"] for m in messages[1:]] == [True] * 9 + [False]
    assert turns >= 9


def test_head_reads_nothing(file):
    messages, _ = send(FileResponse(str(file), chunk_size=1), "HEAD")
    assert [m.get("body") for m in messages] == [None, b""]
    assert dict(messages[0]["headers"])[b"content-length"] == b"10"
    reply = client(lambda: FileResponse(str(file))).request("HEAD", "/f")
    assert (reply.status_code, reply.headers["content-length"], reply.content) == (200, "10", b"")


def test_if_range(file):
    c = client(lambda: FileResponse(str(file)))
    first = c.get("/f")
    old = {"etag": first.headers["etag"], "date": first.headers["last-modified"]}
    for value in old.values():
        same = c.get("/f", headers={"range": "bytes=8-", "if-range": value})
        assert (same.status_code, same.content) == (206, b"89")
    file.write_bytes(b"abcdefghij")
    os.utime(file, (1e9, 1e9))
    for value in (*old.values(), '"other"'):
        changed = c.get("/f", headers={"range": "bytes=8-", "if-range": value})
        assert (changed.status_code, changed.content) == (200, b"abcdefghij")
        assert "content-range" not in changed.headers


@pytest.mark.parametrize(
    "value, status, body",
    [
        ("bytes=2-5", 206, b"2345"),
        ("Bytes=2-5", 206, b"2345"),
        ("bytes=7-", 206, b"789"),
        ("bytes=-2", 206, b"89"),
        ("bytes=2-500", 206, b"23456789"),
        ("bytes=100-200", 416, b""),
        ("bytes=5-2", 416, b""),
        ("bytes=x", 416, b""),
        ("items=0-1", 200, b"0123456789"),
        ("bytes=0-1,5-6", 200, b"0123456789"),
        ("nonsense", 200, b"0123456789"),
    ],
)
def test_range(file, value, status, body):
    reply = client(lambda: FileResponse(str(file))).get("/f", headers={"range": value})
    assert (reply.status_code, reply.content) == (status, body)
    assert reply.headers["content-length"] == str(len(body))
    if status == 416:
        assert reply.headers["content-range"] == "bytes */10"


def test_repeated_headers_are_kept(file):
    response = FileResponse(str(file), headers=[(b"link", b"1"), (b"Link", b"2"), (b"ETag", b"mine")])
    response.set_cookie("a", "1")
    response.set_cookie("b", "2")
    for headers in ({}, {"range": "bytes=0-1"}, {"range": "bytes=90-"}, {"if-none-match": response.etag}):
        messages, _ = send(response, headers=headers)
        names = [k for k, _ in messages[0]["headers"]]
        assert names.count(b"set-cookie") == 2 and names.count(b"link") == 2
        for own in (b"content-type", b"etag", b"last-modified", b"accept-ranges"):
            assert names.count(own) == 1
        assert dict(messages[0]["headers"])[b"etag"] == response.etag.encode()


def test_one_response_object_for_several_requests(file):
    shared = FileResponse(str(file), status=203)
    c = client(lambda: shared)
    etag = c.get("/f").headers["etag"]
    assert c.get("/f", headers={"if-none-match": etag}).status_code == 304
    assert (c.get("/f").status_code, c.get("/f").content) == (203, b"0123456789")
    assert c.get("/f", headers={"range": "bytes=0-1"}).status_code == 206
    assert c.get("/f", headers={"range": "bytes=99-"}).status_code == 416
    assert (c.get("/f").status_code, c.get("/f").headers["content-length"]) == (203, "10")
    shared.status_code = 404
    assert c.get("/f").status_code == 404


def test_a_file_sent_from_a_middleware_has_its_headers(file):
    app = Cheema()

    async def swap(req, call_next):
        return FileResponse(str(file))

    app.use(swap)
    app.get("/f")(lambda: 1)
    reply = TestClient(app).get("/f")
    assert (reply.content, reply.headers["content-length"]) == (b"0123456789", "10")


def test_an_empty_file(tmp_path):
    path = tmp_path / "empty"
    path.write_bytes(b"")
    reply = client(lambda: FileResponse(str(path))).get("/f")
    assert (reply.status_code, reply.content, reply.headers["content-length"]) == (200, b"", "0")
