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

import codecs
import io
import os
import re
import unicodedata
import zipfile
import zlib
from typing import Any, BinaryIO, Iterable, Iterator, Optional, Union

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
_HTML = re.compile(
    rb"(?:<!doctype\s+html|<html|<head|<body|<script|<iframe"
    rb"|<(?:a|b|br|div|font|h1|img|p|style|table|title)[\s/>])", re.I
)
_SVG = re.compile(rb"(?:<!doctype\s+svg|<svg)", re.I)
_XML = re.compile(rb"<\?xml", re.I)
# Two to four letters that a text may well start with ("BMI,age"), so they count only when the rest isn't text.
_LETTERS_ONLY = {b"BM", b"MZ", b"ID3", b"BZh"}
_CONTROL = re.compile(rb"[\x00-\x08\x0e-\x1f\x7f]")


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
            if magic in _LETTERS_ONLY and _is_text(head) and not _CONTROL.search(head):
                break
            if kind == "application/zip":
                return _zip_kind(source)
            return kind
    text = head.removeprefix(codecs.BOM_UTF8)
    markup = _markup_kind(text)
    if markup is not None:
        return markup
    if text and b"\x00" not in text and _is_text(text):
        return "text/plain"
    return "application/octet-stream"


def _is_text(data: bytes) -> bool:
    """Whether this is UTF-8. The 4 KB cut may split the last character."""
    try:
        codecs.getincrementaldecoder("utf-8")().decode(data, final=False)
        return True
    except UnicodeDecodeError:
        return False


def _markup_kind(text: bytes) -> Optional[str]:
    """What HTML, SVG or XML this is, going by its first tag, whatever comes before it."""
    xml = False
    while True:
        text = text.lstrip()
        if text.startswith(b"<!--"):
            _, closed, text = text.partition(b"-->")
            if not closed:  # a browser takes this for HTML
                return "application/xml" if xml else "text/html"
        elif _XML.match(text) or (xml and text.startswith(b"<?")):
            xml = True
            text = text.partition(b"?>")[2]
        else:
            break
    if _SVG.match(text):
        return "image/svg+xml"
    if xml:
        return "application/xml"
    return "text/html" if _HTML.match(text) else None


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
            # Only its first bytes, and only where zipfile unpacks no more than it is asked for.
            if "mimetype" in names and zf.getinfo("mimetype").compress_type in _UNPACKED_IN_STEPS:
                with zf.open("mimetype") as member:
                    declared = member.read(100).decode("ascii", "replace").strip()
                if declared in _ARCHIVE_TYPES:
                    return declared
            if "[Content_Types].xml" in names:
                for prefix, kind in _OFFICE.items():
                    if any(n.startswith(prefix) for n in names):
                        return kind
    except Exception:  # damaged, in one of the many ways zipfile tells of it: check_archive() refuses it
        pass
    return "application/zip"


_UNPACKED_IN_STEPS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)


def _unpack(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> Iterator[bytes]:
    """A member's contents, at most 64 KB at a time.

    Of a bzip2, LZMA or Zstandard member zipfile unpacks all that a read takes in at once, which
    can be gigabytes, so those are unpacked here.
    """
    step = 65536
    if info.compress_type in _UNPACKED_IN_STEPS:
        with zf.open(info) as member:
            while chunk := member.read(step):
                yield chunk
        return
    with zf.open(info):  # nothing is read from it, but this checks the member's own header
        pass
    packed = _Packed(zf.fp, info)
    unpacker, data = _unpacker(info.compress_type, packed)
    while not unpacker.eof:
        if unpacker.needs_input and not data:
            data = packed.read(step)
            if not data:
                return
        chunk = unpacker.decompress(data, step)
        data = b""
        if chunk:
            yield chunk


class _Packed:
    """The bytes of a member as they stand in the archive."""

    def __init__(self, file: Any, info: zipfile.ZipInfo):
        file.seek(info.header_offset)
        header = file.read(30)
        # The header ends with the lengths of the name and the extra field, which follow it.
        self._at = info.header_offset + 30 + int.from_bytes(header[26:28], "little") + int.from_bytes(header[28:30], "little")
        self._left = info.compress_size
        self._file = file

    def read(self, size: int) -> bytes:
        self._file.seek(self._at)
        data = self._file.read(min(size, self._left))
        self._at += len(data)
        self._left -= len(data)
        return data


def _unpacker(method: int, member: Any) -> tuple[Any, bytes]:
    """Something that unpacks this kind of member step by step, and the first bytes to give it."""
    if method == zipfile.ZIP_BZIP2:
        import bz2

        return bz2.BZ2Decompressor(), b""
    if method == zipfile.ZIP_LZMA:
        import lzma

        # A ZIP has its own header here: two bytes of version, the length of the settings, the settings.
        size = int.from_bytes(member.read(4)[2:], "little")
        return lzma.LZMADecompressor(lzma.FORMAT_ALONE, memlimit=256 * 1024 * 1024), member.read(size) + b"\xff" * 8
    if method == 93:
        from compression.zstd import ZstdDecompressor  # Python 3.14

        return ZstdDecompressor(), b""
    raise NotImplementedError(f"compression method {method}")


# What an archive inside the archive starts with, whatever it is called.
_NESTED = re.compile(rb"PK\x03\x04|PK\x05\x06|\x1f\x8b\x08|BZh[1-9]1AY&SY|\xfd7zXZ\x00|7z\xbc\xaf\x27\x1c|Rar!\x1a\x07|.{257}ustar", re.S)
# Kinds of file that are themselves packed this way. They are documents and data, not archives of files.
_PACKED_FORMATS = frozenset(
    "docx docm dotx dotm xlsx xlsm xltx xltm xlsb xlam pptx pptm potx potm ppsx ppsm ppam sldx vsdx vsdm thmx"
    " odt ott ods ots odp otp odg odf odc odb epub pages numbers key xps oxps emz wmz svgz"
    " jar war ear aar apk aab ipa whl egg nupkg vsix xpi crx pbix pbit twbx tdsx qgz mxl"
    " npz pt pth keras rds rda rdata kmz 3mf usdz sketch fig cbz".split()
)


def _is_nested(name: str, head: bytes) -> bool:
    if not _NESTED.match(head):
        return False
    return name.lower().rpartition(".")[2] not in _PACKED_FORMATS and "/embeddings/" not in name.lower()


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
    hold ``..`` are refused, and so are nested archives inside, which a bomb can hide in: by
    their name and by their first bytes, but not documents and the like that are packed
    themselves (``.docx``, ``.jar``...) or what an Office file embeds.
    Sizes come from the archive's own directory, so a member that claims less than it holds is
    caught by reading it with a cap. Raises ``HTTPError(422)``.
    """
    try:
        _check_archive(source, max_files, max_total_size, max_ratio)
    except HTTPError:
        raise
    except Exception:  # zipfile and the decompressors tell of damage in many ways
        raise HTTPError(422, "The archive can't be read") from None


def _check_archive(source: Union[bytes, BinaryIO, Any], max_files: int, max_total_size: int, max_ratio: float) -> None:
    with _open_zip(source) as zf:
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
            read = crc = 0
            head = b""
            for chunk in _unpack(zf, info):
                read += len(chunk)
                crc = zlib.crc32(chunk, crc)
                if read > info.file_size or read > budget:
                    raise HTTPError(422, "The archive would unpack to more than it says")
                if len(head) < 262:
                    head += chunk[:262]
            if read != info.file_size or crc != info.CRC:
                raise HTTPError(422, "The archive can't be read")
            if _is_nested(info.filename, head):
                raise HTTPError(422, "Archives inside archives aren't accepted")
            budget -= read


def _size(upload: Any) -> int:
    if isinstance(upload, (bytes, bytearray)):
        return len(upload)
    if isinstance(upload, memoryview):
        return upload.nbytes
    size = getattr(upload, "size", None)
    if size is not None:
        return size
    f = getattr(upload, "file", upload)
    pos = f.tell()
    try:
        return f.seek(0, os.SEEK_END)
    finally:
        f.seek(pos)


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
    if max_bytes is not None and _size(upload) > max_bytes:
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
    Windows device names get a ``_`` in front, and the name is cut to ``max_length`` letters
    and to the 255 bytes that file systems take (more when ``max_length`` is), keeping its
    extension. An empty result becomes ``default``. Store files under a name you generate
    where you can, and keep this one for display and downloads.
    """
    text = unicodedata.normalize("NFKC", str(name or ""))
    text = text.replace("\\", "/").split("/")[-1]
    text = "".join(ch for ch in text if unicodedata.category(ch)[0] != "C")
    text = _UNSAFE_NAME.sub("_", text).strip(" .")
    text = re.sub(r"_+", "_", text)
    if not text:
        return default
    if text.split(".", 1)[0].rstrip().lower() in _RESERVED_WINDOWS:  # with any extension, as in nul.tar.gz
        text = "_" + text
    stem, ext = os.path.splitext(text)
    ext = ext[:16]
    stem = stem[: max(1, max_length - len(ext))]
    # File systems count bytes, and a letter can be four of them.
    room = max(max_length, 255) - len(ext.encode("utf-8"))
    stem = stem.encode("utf-8")[:room].decode("utf-8", "ignore")
    return (stem + ext).rstrip(" .") or default
