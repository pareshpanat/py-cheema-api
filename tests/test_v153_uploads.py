"""Upload checks: bombs, damaged archives, file types and file names."""
from __future__ import annotations

import asyncio
import gzip
import io
import random
import struct
import sys
import tracemalloc
import zipfile

import pytest

from cheema import HTTPError, UploadFile
from cheema.uploads import check_archive, check_upload, detect_type, safe_filename

METHODS = [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA]
if sys.version_info >= (3, 14):
    METHODS.append(zipfile.ZIP_ZSTANDARD)


def make(*members, method=zipfile.ZIP_DEFLATED) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", method) as zf:
        for name, data in members:
            zf.writestr(name, data)
    return out.getvalue()


def claim(archive: bytes, size: int) -> bytes:
    """The same archive, whose directory says that its last member holds ``size`` bytes."""
    at = archive.rindex(b"PK\x01\x02")
    return archive[: at + 24] + struct.pack("<I", size) + archive[at + 28 :]


def status(source, **options):
    try:
        return asyncio.run(check_upload(source, **options))
    except HTTPError as exc:
        return exc.status


def peak(fn) -> float:
    tracemalloc.start()
    try:
        fn()
        return tracemalloc.get_traced_memory()[1] / 1e6
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("method", METHODS[1:])
def test_a_bomb_is_never_unpacked_whole(method):
    bomb = make(("mimetype", bytes(60_000_000)), method=method)
    assert len(bomb) < 100_000
    for source in (bomb, claim(bomb, 100)):
        assert peak(lambda source=source: status(source)) < 12
        assert peak(lambda source=source: detect_type(source)) < 12
        assert status(source) == 422


@pytest.mark.parametrize("method", METHODS)
def test_ordinary_archives_pass_whatever_packs_them(method):
    rng = random.Random(1)
    members = [("a.txt", b"hello" * 100), ("empty", b""), ("dir/", b""), ("big.dat", rng.randbytes(300_000)), ("zeros", bytes(3000) + rng.randbytes(1000))]
    archive = make(*members, method=method)
    assert status(archive) == "application/zip"
    assert status(io.BytesIO(archive)) == "application/zip"
    check_archive(memoryview(archive))
    with pytest.raises(HTTPError) as exc:
        check_archive(archive, max_total_size=200_000)
    assert exc.value.status == 422


@pytest.mark.parametrize("method", METHODS)
def test_a_damaged_archive_is_a_422(method):
    archive = make(("mimetype", b"application/zip"), ("a.txt", b"some text " * 50), method=method)
    rng = random.Random(7)
    seen = set()
    for _ in range(300):
        broken = bytearray(archive)
        for _ in range(rng.randint(1, 4)):
            broken[rng.randrange(4, len(broken))] = rng.randrange(256)
        seen.add(status(bytes(broken)))
        detect_type(bytes(broken))
    assert seen <= {422, "application/zip", "application/epub+zip"}
    assert 422 in seen
    assert status(claim(archive, 100)) == status(claim(archive, 5000)) == 422


def test_archives_inside_are_found_by_what_they_are():
    inner = make(("x", b"1"))
    for data in (inner, make(), gzip.compress(b"x"), b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07\x01", b"BZh91AY&SY", bytes(257) + b"ustar\x00"):
        for name in ("a.bin", "photo.jpg", "a"):
            assert status(make((name, data))) == 422
    # names were enough before, and still are
    assert status(make(("a.zip", b"not one"))) == 422


def test_documents_that_are_packed_themselves_are_left_alone():
    sheet = make(("[Content_Types].xml", b""), ("xl/workbook.xml", b""))
    image = gzip.compress(b"vector drawing")
    word = make(
        ("[Content_Types].xml", b""), ("word/document.xml", b""), ("word/embeddings/Sheet1.xlsx", sheet),
        ("word/embeddings/oleObject1.bin", sheet), ("word/media/image1.emz", image), ("word/media/image2.svgz", image),
    )
    assert status(word) == detect_type(word) == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    assert status(make(("reports/may.docx", word), ("plan.XLSX", sheet), ("lib.jar", sheet), ("data.npz", sheet))) == "application/zip"
    assert status(make(("notes.txt", b"BZh is how a bzip2 file starts"), ("PK.txt", b"PK means Phil Katz"))) == "application/zip"


def test_max_bytes_counts_every_kind_of_source():
    data = b"x" * 100
    sources = [data, bytearray(data), memoryview(data), memoryview(data).cast("I"), io.BytesIO(data), UploadFile("a", "", io.BytesIO(data), 100)]
    for source in sources:
        assert status(source, max_bytes=99) == 413
        assert status(source, max_bytes=100) == "text/plain"
    f = io.BytesIO(data)
    f.seek(7)
    status(f, max_bytes=100)
    assert f.tell() == 7


@pytest.mark.parametrize(
    ("head", "kind"),
    [
        (b"<!DOCTYPE html><html><body><svg></svg><script>x()</script>", "text/html"),
        (b"\n <html><svg/>", "text/html"),
        (b"<!-- hi --><html>", "text/html"),
        (b"<!-- a --> \n<!-- b --><script>", "text/html"),
        (b"<!-- " + b"x" * 5000 + b"--><script>", "text/html"),
        (b"<img src=x onerror=x()>", "text/html"),
        (b"<DIV>", "text/html"),
        (b"\xef\xbb\xbf<p>", "text/html"),
        (b"<svg xmlns='http://www.w3.org/2000/svg'>", "image/svg+xml"),
        (b"<!-- Generator: Adobe Illustrator --><svg>", "image/svg+xml"),
        (b"<!DOCTYPE svg PUBLIC '-//W3C//DTD SVG 1.1//EN'>", "image/svg+xml"),
        (b"<?xml version='1.0'?>\n<!-- x -->\n<?xml-stylesheet href='a'?><!DOCTYPE svg [<!ENTITY a 'b'>]><svg>", "image/svg+xml"),
        (b"<?xml version='1.0'?><html><svg/></html>", "application/xml"),
        (b"<?xml version='1.0'?><data/>", "application/xml"),
        (b"<?xml version='1.0'", "application/xml"),
        # not markup
        (b"<!-- a comment in Markdown -->\n# Title", "text/plain"),
        (b"<person>ada</person>", "text/plain"),
        (b"<paragraph>", "text/plain"),
        (b"a < b", "text/plain"),
        (b"<?php echo 1;", "text/plain"),
        (b"see <html>", "text/plain"),
        # letters that also start a binary file
        (b"BMI,age\n22.5,41\n", "text/plain"),
        (b"MZ,zone\n", "text/plain"),
        (b"ID3 tags explained", "text/plain"),
        (b"BZh", "text/plain"),
        (b"BM\x36\x00\x00\x00\x00\x00\x00\x00\x36\x00", "image/bmp"),
        (b"MZ\x90\x00\x03\x00", "application/x-msdownload"),
        (b"ID3\x04\x00\x00", "audio/mpeg"),
        (b"BZh91AY&SY\x00\x10\xff", "application/x-bzip2"),
        (b"\xff\xd8\xff\xe0", "image/jpeg"),
        # text in other alphabets
        ("！全角".encode(), "text/plain"),
        ("日本語".encode() * 3000, "text/plain"),
        (b"a" + "日本語".encode() * 3000, "text/plain"),
        (b"aa" + "😀".encode() * 3000, "text/plain"),
        (b"\xef\xbb\xbfhi", "text/plain"),
        (b"caf\xe9 au lait, long enough", "application/octet-stream"),
        (b"a\x00b", "application/octet-stream"),
        (b"", "application/octet-stream"),
    ],
)
def test_detect_type(head, kind):
    assert detect_type(head) == detect_type(io.BytesIO(head)) == kind


def test_a_page_with_a_drawing_in_it_is_not_an_image():
    assert status(b"<!DOCTYPE html><svg></svg><script>", allowed=["image/*"]) == 415


@pytest.mark.parametrize(
    ("name", "safe"),
    [
        ("nul.tar.gz", "_nul.tar.gz"), ("aux .txt", "_aux .txt"), ("CON", "_CON"), ("com1.log", "_com1.log"),
        ("console.txt", "console.txt"), ("null.txt", "null.txt"), ("report.final.pdf", "report.final.pdf"), ("../../etc/passwd", "passwd"),
        ("日" * 300 + ".pdf", "日" * 83 + ".pdf"), ("x" * 300 + ".txt", "x" * 116 + ".txt"), ("a" * 119 + " b", "a" * 119), ("", "file"),
    ],
)
def test_safe_filename(name, safe):
    assert safe_filename(name) == safe


def test_safe_filename_may_be_longer_when_asked():
    assert safe_filename("x" * 400, max_length=300) == "x" * 300
    assert len(safe_filename("é" * 400, max_length=300).encode()) <= 300


@pytest.mark.parametrize("method", METHODS[1:])
def test_archives_pass_with_a_zipfile_that_trusts_only_what_it_read_itself(method, monkeypatch):
    # Later Python versions compare a member's entry with its header in the archive when it is opened.
    opened = zipfile.ZipFile.open

    def strict(self, name, *args, **kwargs):
        if isinstance(name, zipfile.ZipInfo):
            assert name is self.getinfo(name.filename)
        return opened(self, name, *args, **kwargs)

    archive = make(("a.txt", b"hello" * 100), ("big.dat", random.Random(1).randbytes(300_000)), method=method)
    monkeypatch.setattr(zipfile.ZipFile, "open", strict)
    for source in (archive, b"#!/bin/sh\n" + archive):  # also with something in front, as in a self-extracting one
        check_archive(source)
    assert status(archive) == "application/zip"
