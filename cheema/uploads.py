"""Checks for uploaded files: the real file type, archive limits and a safe file name.

A browser's ``Content-Type`` and a file's extension are whatever the sender chose, so a page
of HTML or a script can arrive as ``photo.jpg``. ``check_upload()`` reads the first bytes to
find what the file really is, refuses types you didn't allow, and opens ZIP-based files
(``.zip``, ``.docx``, ``.xlsx``...) to refuse zip bombs and paths that climb out of a folder::

    from cheema import File, UploadFile
    from cheema.uploads import check_upload, safe_filename

    @app.post("/avatars")
    async def avatar(file: UploadFile = File()):
        kind = await check_upload(file, allowed=["image/png", "image/jpeg", "image/webp"], max_bytes=2_000_000)
        name = safe_filename(file.filename)

Standard library only. Problems answer 415 (type), 413 (size) or 422 (archive) as ``HTTPError``.
"""

from __future__ import annotations

import io
import os
import re
import unicodedata
import zipfile
from typing import Any, BinaryIO, Iterable, Optional, Union

from .errors import HTTPError

__all__ = ["detect_type", "check_upload", "check_archive", "safe_filename"]

# (offset, magic bytes, type). Checked in order; the first match wins.
_SIGNATURES: list[tuple[int, bytes, str]] = [
    (0, b"\x89PNG\r\n\x1a\n", "image/png"),
    (0, b"\xff\xd8\xff", "image/jpeg"),
    (0, b"GIF87a", "image/gif"),
    (0, b"GIF89a", "image/gif"),
    (0, b"%PDF-", "application/pdf"),
    (0, b"\x1f\x8b", "application/gzip"),
    (0, b"BZh", "application/x-bzip2"),
    (0, b"\xfd7zXZ\x00", "application/x-xz"),
    (0, b"7z\xbc\xaf\x27\x1c", "application/x-7z-compressed"),
    (0, b"Rar!\x1a\x07", "application/vnd.rar"),
    (0, b"\x28\xb5\x2f\xfd", "application/zstd"),
    (0, b"PK\x03\x04", "application/zip"),
    (0, b"PK\x05\x06", "application/zip"),
    (0, b"\x00\x00\x01\x00", "image/vnd.microsoft.icon"),
    (0, b"BM", "image/bmp"),
    (0, b"II*\x00", "image/tiff"),
    (0, b"MM\x00*", "image/tiff"),
    (0, b"OggS", "audio/ogg"),
    (0, b"fLaC", "audio/flac"),
    (0, b"ID3", "audio/mpeg"),
    (0, b"\x1aE\xdf\xa3", "video/webm"),
    (0, b"\x7fELF", "application/x-executable"),
    (0, b"MZ", "application/x-msdownload"),
    (0, b"\xca\xfe\xba\xbe", "application/x-mach-binary"),
    (0, b"\xcf\xfa\xed\xfe", "application/x-mach-binary"),
    (0, b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "application/x-ole-storage"),
    (0, b"SQLite format 3\x00", "application/vnd.sqlite3"),
]
_OFFICE = {
    "word/": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xl/": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "ppt/": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}
_ARCHIVE_TYPES = {"application/zip", *_OFFICE.values(), "application/epub+zip", "application/vnd.oasis.opendocument.text", "application/vnd.oasis.opendocument.spreadsheet"}
_HTML = re.compile(rb"^\s*(?:<!doctype\s+html|<html|<head|<body|<script|<iframe|<svg|<\?xml)", re.I)


def _head(source: Union[bytes, BinaryIO, Any], size: int = 4096) -> bytes:
    if isinstance(source, (bytes, bytearray, memoryview)):
        return bytes(source[:size])
    f = getattr(source, "file", source)
    pos = f.tell()
    try:
        f.seek(0)
        return f.read(size)
    finally:
        f.seek(pos)


def detect_type(source: Union[bytes, BinaryIO, Any]) -> str:
    """The file's real type from its first bytes, whatever its name or ``Content-Type`` says.

    ``source`` is bytes, a file object or an ``UploadFile``. ZIP files are looked into to tell
    Word, Excel and PowerPoint files apart. HTML, SVG and XML come back as ``text/html``,
    ``image/svg+xml`` and ``application/xml`` (they can carry scripts), other text as
    ``text/plain``, and anything else as ``application/octet-stream``.
    """
    head = _head(source)
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio/wav"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"avif", b"avis"):
            return "image/avif"
        if brand in (b"heic", b"heix", b"mif1", b"msf1"):
            return "image/heic"
        if brand.startswith(b"M4A"):
            return "audio/mp4"
        return "video/mp4"
    if head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio/mpeg"
    for offset, magic, kind in _SIGNATURES:
        if head[offset : offset + len(magic)] == magic:
            if kind == "application/zip":
                return _zip_kind(source)
            return kind
    text = head.lstrip(b"\xef\xbb\xbf")
    if _HTML.match(text):
        lowered = text.lower()
        if b"<svg" in lowered:
            return "image/svg+xml"
        if lowered.lstrip().startswith(b"<?xml"):
            return "application/xml"
        return "text/html"
    if text and b"\x00" not in text:
        try:
            text.decode("utf-8")
            return "text/plain"
        except UnicodeDecodeError:
            # the 4 KB cut may split a character: try without the last few bytes
            try:
                text[:-3].decode("utf-8")
                return "text/plain"
            except UnicodeDecodeError:
                pass
    return "application/octet-stream"


def _open_zip(source: Union[bytes, BinaryIO, Any]) -> zipfile.ZipFile:
    if isinstance(source, (bytes, bytearray, memoryview)):
        return zipfile.ZipFile(io.BytesIO(bytes(source)))
    f = getattr(source, "file", source)
    f.seek(0)
    return zipfile.ZipFile(f)


def _zip_kind(source: Union[bytes, BinaryIO, Any]) -> str:
    try:
        with _open_zip(source) as zf:
            names = zf.namelist()[:2000]
            if "mimetype" in names:
                declared = zf.read("mimetype")[:100].decode("ascii", "replace").strip()
                if declared in _ARCHIVE_TYPES:
                    return declared
            if "[Content_Types].xml" in names:
                for prefix, kind in _OFFICE.items():
                    if any(n.startswith(prefix) for n in names):
                        return kind
    except (zipfile.BadZipFile, OSError, KeyError):
        pass
    return "application/zip"


def check_archive(
    source: Union[bytes, BinaryIO, Any],
    *,
    max_files: int = 1000,
    max_total_size: int = 100_000_000,
    max_ratio: float = 100.0,
) -> None:
    """Refuse a ZIP-based file that would unpack too large, holds too many files, or has unsafe paths.

    ``max_ratio`` is the largest unpacked-to-packed size allowed for the whole archive and for
    each member (zip bombs reach thousands). Paths that start with ``/`` or a drive letter or
    hold ``..`` are refused, and so are nested archives inside, which a bomb can hide in.
    Sizes come from the archive's own directory, so a member that claims less than it holds is
    caught by reading it with a cap. Raises ``HTTPError(422)``.
    """
    try:
        zf = _open_zip(source)
    except (zipfile.BadZipFile, OSError):
        raise HTTPError(422, "The archive can't be read") from None
    with zf:
        infos = zf.infolist()
        if len(infos) > max_files:
            raise HTTPError(422, f"The archive holds more than {max_files} files")
        total = 0
        packed_total = 0
        for info in infos:
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or re.match(r"^[A-Za-z]:", name) or ".." in name.split("/"):
                raise HTTPError(422, "The archive has a file path that leaves its folder")
            if info.flag_bits & 0x1:
                raise HTTPError(422, "Encrypted archives aren't accepted")
            total += info.file_size
            packed_total += info.compress_size
            if total > max_total_size:
                raise HTTPError(422, f"The archive would unpack to more than {max_total_size} bytes")
            if info.compress_size and info.file_size / info.compress_size > max_ratio:
                raise HTTPError(422, "The archive is compressed too much to be safe")
            if name.lower().endswith((".zip", ".gz", ".7z", ".rar", ".bz2", ".xz", ".tar", ".tgz")):
                raise HTTPError(422, "Archives inside archives aren't accepted")
        if packed_total and total / packed_total > max_ratio:
            raise HTTPError(422, "The archive is compressed too much to be safe")
        budget = max_total_size
        for info in infos:  # the directory can lie: read with a cap
            if info.is_dir():
                continue
            with zf.open(info) as member:
                read = 0
                while True:
                    chunk = member.read(65536)
                    if not chunk:
                        break
                    read += len(chunk)
                    if read > info.file_size or read > budget:
                        raise HTTPError(422, "The archive would unpack to more than it says")
                budget -= read


async def check_upload(
    upload: Any,
    *,
    allowed: Optional[Iterable[str]] = None,
    max_bytes: Optional[int] = None,
    archives: bool = True,
    max_files: int = 1000,
    max_total_size: int = 100_000_000,
    max_ratio: float = 100.0,
) -> str:
    """Check an ``UploadFile`` (or bytes) and return its real type. Raises ``HTTPError``.

    ``allowed`` lists accepted types (``"image/png"``, or ``"image/*"`` for any image); the type
    comes from the file's bytes, never its name or ``Content-Type``. ``max_bytes`` caps the
    size (413). ZIP-based types are checked with ``check_archive()`` unless ``archives=False``.
    """
    size = getattr(upload, "size", None)
    if size is None:
        size = len(upload) if isinstance(upload, (bytes, bytearray)) else None
    if max_bytes is not None and size is not None and size > max_bytes:
        raise HTTPError(413, "The file is too large", {"max_bytes": max_bytes})
    kind = detect_type(upload)
    if allowed is not None:
        wanted = [a.lower() for a in allowed]
        ok = any(kind == a or (a.endswith("/*") and kind.startswith(a[:-1])) for a in wanted)
        if not ok:
            raise HTTPError(415, "This type of file isn't accepted", {"type": kind, "allowed": list(wanted)})
    if archives and kind in _ARCHIVE_TYPES:
        check_archive(upload, max_files=max_files, max_total_size=max_total_size, max_ratio=max_ratio)
    return kind


_UNSAFE_NAME = re.compile(r"[^\w.\- ]+", re.UNICODE)
_RESERVED_WINDOWS = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def safe_filename(name: Optional[str], *, default: str = "file", max_length: int = 120) -> str:
    """A file name that is safe to store and show: no folders, no hidden or reserved names.

    Folder parts and control characters are dropped, characters other than letters, digits,
    ``.``, ``-``, ``_`` and spaces become ``_``, a leading dot is removed (no hidden files),
    Windows device names get a ``_`` in front, and the name is cut to ``max_length`` keeping
    its extension. An empty result becomes ``default``. Store files under a name you generate
    where you can, and keep this one for display and downloads.
    """
    text = unicodedata.normalize("NFKC", str(name or ""))
    text = text.replace("\\", "/").split("/")[-1]
    text = "".join(ch for ch in text if unicodedata.category(ch)[0] != "C")
    text = _UNSAFE_NAME.sub("_", text).strip(" .")
    text = re.sub(r"_+", "_", text)
    if not text:
        return default
    stem, ext = os.path.splitext(text)
    if stem.lower() in _RESERVED_WINDOWS:
        stem = "_" + stem
    ext = ext[:16]
    stem = stem[: max(1, max_length - len(ext))]
    return (stem + ext) or default
